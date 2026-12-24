# coding: utf-8
"""聊天 SSE 可见文本的自适应字符桶。

该模块只负责每个 subscriber 的显示节奏，不参与模型读取、Agent 解析、
工具执行、SessionStream 快照或消息落盘。
"""

import json
import math
import time
import unicodedata


class AdaptiveCharacterBucket:
    """把正文/思考 SSE 转换为按字符速率发送的小批次。"""

    PACED_EVENTS = frozenset(("message", "message_think"))

    # 正常显示速度跟随最近源流 EWMA，覆盖模型 tps 50–300 的区间；
    # 超过上限时由积压加速档追赶。
    TICK_SECONDS = 0.014
    DEFAULT_CPS = 90.0
    MIN_CPS = 50.0
    MAX_SOURCE_CPS = 300.0
    SOURCE_EWMA_ALPHA = 0.25

    # queue 只有事件数，使用模型 chunk 平均字符数估算待显示字符量。
    CHUNK_EWMA_ALPHA = 0.20
    INITIAL_CHUNK_CHARS = 4.0

    # (待显示字符阈值, 最低追赶字速)，0 表示过载时放弃平滑。
    BACKLOG_LEVELS = (
        (1024, 0.0),
        (512, 620.0),
        (256, 420.0),
        (96, 260.0),
        (32, 150.0),
    )
    MAX_TAIL_SECONDS = 4.5
    REPLAY_MIN_CPS = 420.0

    def __init__(self, pack_event, sleep, monotonic=None):
        self._pack_event = pack_event
        self._sleep = sleep
        self._monotonic = monotonic or time.monotonic
        self.reset()

    def reset(self):
        """重置当前 subscriber 的速率观察和发送状态。"""
        self._last_visible_sent_at = None
        self._last_visible_received_at = None
        self._source_cps = self.DEFAULT_CPS
        self._average_chunk_chars = self.INITIAL_CHUNK_CHARS

    @property
    def source_cps(self):
        return self._source_cps

    @property
    def average_chunk_chars(self):
        return self._average_chunk_chars

    def transform(self, event, backlog_size, minimum_cps=0.0):
        """将一个内部 SSE 事件转换为零个或多个待写出的 SSE 事件。

        ``backlog_size`` 是返回当前 subscriber queue 深度的 callable，确保
        每个字符批次都能看到最新积压并及时加速或逃逸。
        ``minimum_cps`` 只用于 Resume 等追赶场景；默认值不改变实时流节奏。
        """
        visible = self.parse_visible_event(event)
        if not visible:
            yield event
            return

        event_name, text = visible
        if not text:
            yield event
            return

        backlog = self._read_backlog(backlog_size)
        received_at = self._monotonic()
        receive_elapsed = (
            None if self._last_visible_received_at is None
            else max(0.0, received_at - self._last_visible_received_at)
        )
        self._source_cps = self.update_source_rate(
            self._source_cps,
            len(text),
            receive_elapsed,
            backlog,
        )
        self._last_visible_received_at = received_at
        self._average_chunk_chars = (
            self._average_chunk_chars * (1.0 - self.CHUNK_EWMA_ALPHA)
            + len(text) * self.CHUNK_EWMA_ALPHA
        )

        remaining = text
        first_piece = True
        while remaining:
            backlog = self._read_backlog(backlog_size)
            backlog_chars = len(remaining) + backlog * self._average_chunk_chars
            target_cps = self.select_rate(backlog_chars, self._source_cps)

            # 极端积压直接发送当前事件剩余内容，不能让显示效果反压 Agent。
            if target_cps <= 0:
                if first_piece:
                    yield event
                else:
                    yield self._pack_event(event=event_name, data=remaining)
                self._last_visible_sent_at = self._monotonic()
                return

            target_cps = max(target_cps, minimum_cps)
            batch_limit = self.batch_size(target_cps)
            piece, remaining = self.take_text_prefix(remaining, batch_limit)
            now = self._monotonic()
            elapsed = (
                None if self._last_visible_sent_at is None
                else max(0.0, now - self._last_visible_sent_at)
            )
            delay = self.batch_delay(len(piece), target_cps, elapsed)
            if delay > 0:
                self._sleep(delay)

            # 未拆分时保留原 SSE；拆分后只重打包可见文本，累计语义不变。
            if first_piece and not remaining and piece == text:
                output_event = event
            else:
                output_event = self._pack_event(event=event_name, data=piece)
            self._last_visible_sent_at = self._monotonic()
            yield output_event
            first_piece = False

    @staticmethod
    def _read_backlog(backlog_size):
        try:
            return max(0, int(backlog_size()))
        except (AttributeError, NotImplementedError, TypeError, ValueError):
            return 0

    @classmethod
    def is_visible_event(cls, event):
        if not isinstance(event, str):
            return False
        first_line = event.partition("\n")[0]
        if not first_line.startswith("event:"):
            return False
        return first_line[6:].strip() in cls.PACED_EVENTS

    @classmethod
    def parse_visible_event(cls, event):
        """解析面板生成的可见 SSE；解析失败时由调用方原样透传。"""
        if not cls.is_visible_event(event):
            return None
        event_name = None
        data_lines = []
        for line in event.replace("\r\n", "\n").split("\n"):
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                value = line[5:]
                if value.startswith(" "):
                    value = value[1:]
                data_lines.append(value)
        if event_name not in cls.PACED_EVENTS or not data_lines:
            return None

        payload = "\n".join(data_lines)
        # sse_pack 对普通文本不加 JSON 引号；兼容历史调用方的 JSON 字符串。
        if (len(payload) >= 2
                and payload[0] == payload[-1]
                and payload[0] in ('"', "'")):
            try:
                decoded = json.loads(payload)
                if not isinstance(decoded, str):
                    return None
                payload = decoded
            except (TypeError, ValueError):
                payload = payload[1:-1]
        else:
            # 与当前前端对普通 message/message_think 的换行处理一致。
            payload = payload.replace("\\n", "\n")
        return event_name, payload

    @classmethod
    def update_source_rate(cls, current_cps, chars, elapsed, backlog):
        """用观察到的可见文本到达速率更新 EWMA。"""
        if elapsed is None or chars <= 0:
            return current_cps
        sample_cps = chars / max(elapsed, 0.001)
        if backlog > 0:
            # queue 已积压时，消费端耗时不能被误判成模型变慢。
            sample_cps = max(sample_cps, cls.MAX_SOURCE_CPS)
        sample_cps = min(sample_cps, 2000.0)
        alpha = cls.SOURCE_EWMA_ALPHA
        return current_cps * (1.0 - alpha) + sample_cps * alpha

    @classmethod
    def select_rate(cls, backlog_chars, source_cps):
        """按源流 EWMA 和待显示字符数选择字符/秒；0 表示逃逸。"""
        normal_cps = min(cls.MAX_SOURCE_CPS, max(cls.MIN_CPS, source_cps))
        for threshold, catchup_cps in cls.BACKLOG_LEVELS:
            if backlog_chars > threshold:
                if catchup_cps <= 0:
                    return 0.0
                return max(normal_cps, catchup_cps)
        return normal_cps

    @classmethod
    def batch_size(cls, target_cps):
        """按显示 tick 计算单个 SSE 批次的目标字符数。"""
        return max(1, int(math.ceil(target_cps * cls.TICK_SECONDS)))

    @staticmethod
    def batch_delay(chars, target_cps, elapsed_seconds):
        """按本批字符数补足目标字符速率所需的等待。"""
        if elapsed_seconds is None or target_cps <= 0 or chars <= 0:
            return 0.0
        return max(0.0, chars / target_cps - elapsed_seconds)

    @staticmethod
    def take_text_prefix(text, limit):
        """按 code point 截取，并避免拆开常见组合字符和 ZWJ emoji。"""
        if len(text) <= limit:
            return text, ""
        end = max(1, min(len(text), limit))

        def extends_previous(character):
            codepoint = ord(character)
            return (
                bool(unicodedata.combining(character))
                or character == "\u200d"
                or 0xFE00 <= codepoint <= 0xFE0F
                or 0xE0100 <= codepoint <= 0xE01EF
                or 0x1F3FB <= codepoint <= 0x1F3FF
                or 0xE0020 <= codepoint <= 0xE007F
            )

        while end < len(text):
            current = text[end]
            previous = text[end - 1]
            if extends_previous(current) or previous == "\u200d":
                end += 1
                continue
            # 两个区域指示符组成一个旗帜 emoji，避免从中间切开。
            if 0x1F1E6 <= ord(current) <= 0x1F1FF:
                regional_count = 0
                cursor = end - 1
                while (cursor >= 0
                       and 0x1F1E6 <= ord(text[cursor]) <= 0x1F1FF):
                    regional_count += 1
                    cursor -= 1
                if regional_count % 2 == 1:
                    end += 1
                    continue
            break
        return text[:end], text[end:]
