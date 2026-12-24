from . import register_tool
from .base import _xml_response, require_absolute_path
from ..alpha_runtime.file_safety import guarded_edit
import os
import re
import difflib
from typing import Generator

_UTF8_BOM = "\ufeff"


def _normalize_line_endings(text: str) -> str:
    return text.replace("\r\n", "\n")


def _detect_line_ending(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _convert_to_line_ending(text: str, ending: str) -> str:
    normalized = _normalize_line_endings(text)
    return normalized if ending == "\n" else normalized.replace("\n", "\r\n")


def _split_bom(text: str):
    if text.startswith(_UTF8_BOM):
        return _UTF8_BOM, text[1:]
    return "", text


def _levenshtein(a: str, b: str) -> int:
    if not a: return len(b)
    if not b: return len(a)

    if len(a) > len(b):
        a, b = b, a

    previous_row = range(len(b) + 1)
    for i, c1 in enumerate(a):
        current_row = [i + 1]
        for j, c2 in enumerate(b):
            insertions = previous_row[j + 1] + 1
            deletions = current_row[j] + 1
            substitutions = previous_row[j] + (c1 != c2)
            current_row.append(min(insertions, deletions, substitutions))
        previous_row = current_row

    return previous_row[-1]


def _simple_replacer(content: str, find: str) -> Generator[str, None, None]:
    if find in content:
        yield find


def _line_trimmed_replacer(content: str, find: str) -> Generator[str, None, None]:
    c_lines = content.split('\n')
    f_lines = find.split('\n')

    if f_lines and f_lines[-1] == "":
        f_lines.pop()

    if len(f_lines) > len(c_lines):
        return

    offsets = [0]
    curr = 0
    for line in c_lines:
        curr += len(line) + 1
        offsets.append(curr)

    for i in range(len(c_lines) - len(f_lines) + 1):
        match = True
        for j in range(len(f_lines)):
            if c_lines[i + j].strip() != f_lines[j].strip():
                match = False
                break

        if match:
            start_idx = offsets[i]
            end_line_idx = i + len(f_lines) - 1
            end_idx = offsets[end_line_idx] + len(c_lines[end_line_idx])
            yield content[start_idx:end_idx]


def _block_anchor_replacer(content: str, find: str) -> Generator[str, None, None]:
    c_lines = content.split('\n')
    f_lines = find.split('\n')

    if len(f_lines) < 3: return
    if f_lines[-1] == "": f_lines.pop()

    first = f_lines[0].strip()
    last = f_lines[-1].strip()
    search_block_size = len(f_lines)
    max_line_delta = max(1, int(search_block_size * 0.25))

    candidates = []
    for i in range(len(c_lines)):
        if c_lines[i].strip() != first: continue

        for j in range(i + 2, len(c_lines)):
            if c_lines[j].strip() == last:
                actual_block_size = j - i + 1
                if abs(actual_block_size - search_block_size) <= max_line_delta:
                    candidates.append((i, j))
                break

    if not candidates: return

    SINGLE_THRESHOLD = 0.65

    offsets = [0]
    curr = 0
    for line in c_lines:
        curr += len(line) + 1
        offsets.append(curr)

    def get_text(start_line, end_line):
        start_idx = offsets[start_line]
        end_idx = offsets[end_line] + len(c_lines[end_line])
        return content[start_idx:end_idx]

    if len(candidates) == 1:
        start, end = candidates[0]
        actual_size = end - start + 1

        similarity = 0.0
        lines_to_check = min(search_block_size - 2, actual_size - 2)

        if lines_to_check > 0:
            for j in range(1, min(search_block_size - 1, actual_size - 1)):
                c_line = c_lines[start + j].strip()
                f_line = f_lines[j].strip()
                max_len = max(len(c_line), len(f_line))
                if max_len == 0: continue
                dist = _levenshtein(c_line, f_line)
                similarity += (1.0 - dist / max_len) / lines_to_check
                if similarity >= SINGLE_THRESHOLD: break
        else:
            similarity = 1.0

        if similarity >= SINGLE_THRESHOLD:
            yield get_text(start, end)
        return

    best_match = None
    max_sim = -1.0

    for cand in candidates:
        start, end = cand
        actual_size = end - start + 1
        similarity = 0.0
        lines_to_check = min(search_block_size - 2, actual_size - 2)

        if lines_to_check > 0:
            for j in range(1, min(search_block_size - 1, actual_size - 1)):
                c_line = c_lines[start + j].strip()
                f_line = f_lines[j].strip()
                max_len = max(len(c_line), len(f_line))
                if max_len == 0: continue
                dist = _levenshtein(c_line, f_line)
                similarity += (1.0 - dist / max_len)
            similarity /= lines_to_check
        else:
            similarity = 1.0

        if similarity > max_sim:
            max_sim = similarity
            best_match = cand

    MULTIPLE_THRESHOLD = 0.65
    if max_sim >= MULTIPLE_THRESHOLD and best_match:
        yield get_text(best_match[0], best_match[1])


def _whitespace_normalized_replacer(content: str, find: str) -> Generator[str, None, None]:
    def normalize(s):
        return re.sub(r'\s+', ' ', s).strip()

    norm_find = normalize(find)
    c_lines = content.split('\n')

    for i, line in enumerate(c_lines):
        if normalize(line) == norm_find:
            yield line
        else:
            norm_line = normalize(line)
            if norm_find in norm_line:
                words = find.strip().split()
                if words:
                    pattern = r'\s+'.join(re.escape(w) for w in words)
                    try:
                        match = re.search(pattern, line)
                        if match:
                            yield match.group(0)
                    except:
                        pass

    f_lines = find.split('\n')
    if len(f_lines) > 1:
        for i in range(len(c_lines) - len(f_lines) + 1):
            block = c_lines[i: i + len(f_lines)]
            block_str = '\n'.join(block)
            if normalize(block_str) == norm_find:
                yield '\n'.join(block)


def _indentation_flexible_replacer(content: str, find: str) -> Generator[str, None, None]:
    def remove_indent(text):
        lines = text.split('\n')
        non_empty = [l for l in lines if l.strip()]
        if not non_empty: return text

        min_indent = min(len(l) - len(l.lstrip()) for l in non_empty)
        return '\n'.join(l[min_indent:] if l.strip() else l for l in lines)

    norm_find = remove_indent(find)
    c_lines = content.split('\n')
    f_lines = find.split('\n')

    if len(f_lines) > len(c_lines): return

    for i in range(len(c_lines) - len(f_lines) + 1):
        block = '\n'.join(c_lines[i: i + len(f_lines)])
        if remove_indent(block) == norm_find:
            yield block


def _escape_normalized_replacer(content: str, find: str) -> Generator[str, None, None]:
    def unescape(s):
        ret = ""
        i = 0
        while i < len(s):
            if s[i] == '\\' and i + 1 < len(s):
                c = s[i + 1]
                if c == 'n':
                    ret += '\n'
                elif c == 't':
                    ret += '\t'
                elif c == 'r':
                    ret += '\r'
                elif c in ["'", '"', '`', '\\', '$']:
                    ret += c
                else:
                    ret += '\\' + c
                i += 2
            else:
                ret += s[i]
                i += 1
        return ret

    unescaped_find = unescape(find)

    if unescaped_find in content:
        yield unescaped_find

    c_lines = content.split('\n')
    f_lines = unescaped_find.split('\n')

    if len(f_lines) > len(c_lines): return

    for i in range(len(c_lines) - len(f_lines) + 1):
        block = '\n'.join(c_lines[i: i + len(f_lines)])
        if unescape(block) == unescaped_find:
            yield block


def _trimmed_boundary_replacer(content: str, find: str) -> Generator[str, None, None]:
    trimmed_find = find.strip()
    if trimmed_find == find: return

    if trimmed_find in content:
        yield trimmed_find

    c_lines = content.split('\n')
    f_lines = find.split('\n')

    if len(f_lines) > len(c_lines): return

    for i in range(len(c_lines) - len(f_lines) + 1):
        block = '\n'.join(c_lines[i: i + len(f_lines)])
        if block.strip() == trimmed_find:
            yield block


def _context_aware_replacer(content: str, find: str) -> Generator[str, None, None]:
    f_lines = find.split('\n')
    if len(f_lines) < 3: return
    if f_lines[-1] == "": f_lines.pop()

    first = f_lines[0].strip()
    last = f_lines[-1].strip()

    c_lines = content.split('\n')

    offsets = [0]
    curr = 0
    for line in c_lines:
        curr += len(line) + 1
        offsets.append(curr)

    def get_text(start_line, end_line):
        start_idx = offsets[start_line]
        end_idx = offsets[end_line] + len(c_lines[end_line])
        return content[start_idx:end_idx]

    for i in range(len(c_lines)):
        if c_lines[i].strip() != first: continue

        for j in range(i + 2, len(c_lines)):
            if c_lines[j].strip() == last:
                block_lines = c_lines[i: j + 1]

                if len(block_lines) == len(f_lines):
                    matching = 0
                    total_non_empty = 0

                    for k in range(1, len(block_lines) - 1):
                        c_l = block_lines[k].strip()
                        f_l = f_lines[k].strip()
                        if c_l or f_l:
                            total_non_empty += 1
                            if c_l == f_l:
                                matching += 1

                    if total_non_empty == 0 or (matching / total_non_empty >= 0.5):
                        yield get_text(i, j)
                        return


def _multi_occurrence_replacer(content: str, find: str) -> Generator[str, None, None]:
    start = 0
    while True:
        idx = content.find(find, start)
        if idx == -1: break
        yield find
        start = idx + len(find)


def _is_disproportionate_match(search: str, old_string: str) -> bool:
    old_lines = len(old_string.split('\n'))
    search_lines = len(search.split('\n'))
    if search_lines >= max(old_lines + 3, old_lines * 2):
        return True
    if old_lines == 1:
        return False
    old_len = len(old_string.strip())
    return len(search.strip()) > max(old_len + 500, old_len * 4)


def _perform_replace(content: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
    if old_string == new_string:
        raise ValueError("No changes to apply: old_string and new_string are identical.")
    if old_string == "":
        raise ValueError(
            "old_string cannot be empty when editing an existing file. "
            "Provide the exact text to replace, or use Write for an intentional full-file replacement."
        )

    # Exact-match preflight: fuzzy fallback may resolve a missing exact match,
    # but must never resolve ambiguity between multiple exact matches.
    first_index = content.find(old_string)
    if first_index != -1:
        if replace_all:
            return content.replace(old_string, new_string)
        last_index = content.rfind(old_string)
        if first_index != last_index:
            raise ValueError(
                "Found multiple exact matches for old_string. "
                "Provide more surrounding context to make the match unique."
            )
        return (
                content[:first_index]
                + new_string
                + content[first_index + len(old_string):]
        )

    replacers = [
        _simple_replacer,
        _line_trimmed_replacer,
        _block_anchor_replacer,
        _whitespace_normalized_replacer,
        _indentation_flexible_replacer,
        _escape_normalized_replacer,
        _trimmed_boundary_replacer,
        _context_aware_replacer,
        _multi_occurrence_replacer
    ]

    not_found = True

    for replacer in replacers:
        for search in replacer(content, old_string):
            index = content.find(search)
            if index == -1: continue

            not_found = False

            if _is_disproportionate_match(search, old_string):
                raise ValueError(
                    "Refusing replacement because the matched span is much larger than old_string. "
                    "Re-read the file and provide the full exact old_string for the intended replacement."
                )

            if replace_all:
                return content.replace(search, new_string)

            last_index = content.rfind(search)
            if index != last_index:
                continue

            return content[:index] + new_string + content[index + len(search):]

    if not_found:
        raise ValueError(
            "Could not find a suitable match for old_string. "
            "Re-read the file and provide the exact target text with enough surrounding context."
        )

    raise ValueError(
        "Found multiple matches for old_string. Provide more surrounding context to make the match unique.")


def _apply_edit(content: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
    """按文件原格式执行替换：保持 UTF-8 BOM 与 CRLF/LF。"""
    bom, body = _split_bom(content)
    ending = _detect_line_ending(body)
    old = _convert_to_line_ending(old_string, ending)
    replacement = _convert_to_line_ending(new_string, ending)

    if old == replacement:
        raise ValueError("No changes to apply after normalizing line endings.")

    edited = _perform_replace(body, old, replacement, replace_all)
    new_bom, edited_body = _split_bom(edited)
    return (bom or new_bom) + edited_body


def _trim_diff(diff: str) -> str:
    lines = diff.split('\n')
    content_lines = [l for l in lines if
                     (l.startswith('+') or l.startswith('-') or l.startswith(' ')) and not l.startswith(
                         '---') and not l.startswith('+++')]

    if not content_lines: return diff

    min_indent = float('inf')
    for line in content_lines:
        content = line[1:]
        if content.strip():
            match = re.match(r'^(\s*)', content)
            if match:
                min_indent = min(min_indent, len(match.group(1)))

    if min_indent == float('inf') or min_indent == 0:
        return diff

    trimmed_lines = []
    for line in lines:
        if (line.startswith('+') or line.startswith('-') or line.startswith(' ')) and not line.startswith(
                '---') and not line.startswith('+++'):
            prefix = line[0]
            content = line[1:]
            trimmed_lines.append(prefix + content[min_indent:])
        else:
            trimmed_lines.append(line)

    return '\n'.join(trimmed_lines)


@register_tool(category="Agent", name_cn="精确修改文件", risk_level="high", parallel_safe=False)
class Edit:
    """局部修改现有 UTF-8 文件时使用，返回 diff；先 Read 当前版本。新建或整体重写用 Write。
    优先精确匹配，允许有限的空白、缩进和上下文容错；默认须唯一匹配，多处匹配时增加上下文或使用 replace_all。
    复制 Read 正文须去掉行号前缀；插入时用唯一现有文本作锚点，并在 new_string 中保留它。
    Args:
        file_path: 文件绝对路径。
        old_string: 要替换的现有文本，不能为空。
        new_string: 替换文本；空串删除匹配内容。
        replace_all: 是否替换全部匹配项。
    """

    def execute(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
        try:
            require_absolute_path(file_path, "file_path")
            if not os.path.exists(file_path):
                return _xml_response("Edit", "error", f"File not found: {file_path}")

            guarded = guarded_edit(
                file_path,
                lambda content: _apply_edit(
                    content, old_string, new_string, replace_all
                ),
            )
            if guarded is None:
                with open(file_path, 'r', encoding='utf-8', newline='') as f:
                    content = f.read()
                new_content = _apply_edit(content, old_string, new_string, replace_all)
                with open(file_path, 'w', encoding='utf-8', newline='') as f:
                    f.write(new_content)
            else:
                content, new_content = guarded

            # Generate diff for display; normalize line endings to avoid CRLF-only noise.
            _old_bom, diff_old = _split_bom(content)
            _new_bom, diff_new = _split_bom(new_content)
            diff_old = _normalize_line_endings(diff_old)
            diff_new = _normalize_line_endings(diff_new)
            diff_gen = difflib.unified_diff(
                diff_old.splitlines(keepends=True),
                diff_new.splitlines(keepends=True),
                fromfile=file_path,
                tofile=file_path,
                n=3  # Context lines
            )
            diff = "".join(diff_gen)

            # Trim diff using the ported function
            trimmed_diff = _trim_diff(diff)

            return _xml_response("Edit", "done",
                                 f"Edit applied successfully.\n<file_changes>\nThe toolcall made the following changes to the file `{file_path}`:\n```\n{trimmed_diff}\n```\n</file_changes>")
        except UnicodeDecodeError:
            return _xml_response(
                "Edit", "error",
                "File is not valid UTF-8; expected UTF-8 (a leading BOM is allowed)."
            )
        except Exception as e:
            return _xml_response("Edit", "error", str(e))