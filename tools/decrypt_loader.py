#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
decrypt_loader.py — 静态还原 kx.btqyb.top 安装器的 ELF 外壳

原始 install_panel.sh 不是脚本，而是一个 83KB 的 x86-64 ELF 加载器：
  * .text 只有 0xb70 字节；真正的脚本以加密形式放在 .data (0x602100, len 0x11cfd)
  * 0x400bed  初始化 RC4 风格 S 盒（恒等置换）
  * 0x400c48  "吸收"函数：用数据字节扰动 S 盒（不修改数据本身）
  * 0x400d2b  RC4 PRGA：异或解密，同时推进 i/j
  * 首次运行：解密字符串并拼出  bash -c "exec '<自身>' \"$@\""，再 exec 自己
  * 二次运行（环境变量 x<pid>=<pid> <argc> 仍在）：解密 0x60406d 处 0xee68
    字节的 bash 脚本，然后 execvp("/bin/bash", [..., "-c", 脚本, ...])
  * 0x602288 处标志解密后为 1，因此不会把 /bin/bash 的 stat 结构喂进密钥流

本脚本完全模拟上述状态机（全部确定性，不依赖 PID），得到内层脚本。
用法: python3 tools/decrypt_loader.py original/install_panel.sh extracted/install_panel.inner.sh
"""
import hashlib
import os
import sys


class Cipher:
    """对应 0x400bed / 0x400c48 / 0x400d2b 三个函数。"""

    def __init__(self):
        self.S = list(range(256))
        self.i = 0
        self.j = 0
        self.k = 0

    def absorb(self, buf, ln):
        """0x400c48: 数据驱动 S 盒扰动。内层 do-while 直到 i 回绕到 0。"""
        S, i, k = self.S, self.i, self.k
        p = 0
        remaining = ln
        while remaining > 0:
            while True:
                temp = S[i]
                k = (k + temp) & 0xFF
                d = buf[p + (i % remaining)]
                k = (k + d) & 0xFF
                S[i], S[k] = S[k], temp
                i = (i + 1) & 0xFF
                if i == 0:
                    break
            p += 256
            remaining -= 256
        self.i, self.k = i, k

    def xor(self, buf, ln):
        """0x400d2b: 标准 RC4 PRGA，原地异或。"""
        S, i, j = self.S, self.i, self.j
        for p in range(ln):
            i = (i + 1) & 0xFF
            temp = S[i]
            j = (j + temp) & 0xFF
            S[i], S[j] = S[j], temp
            temp = (temp + S[i]) & 0xFF
            buf[p] ^= S[temp]
        self.i, self.j = i, j
        return bytes(buf)


def file_off(vaddr):
    if 0x6020E0 <= vaddr < 0x613DFD:
        return vaddr - 0x600000
    if 0x400B00 <= vaddr < 0x4016E0:
        return vaddr - 0x400000
    raise ValueError("unmapped vaddr %#x" % vaddr)


def main():
    src = sys.argv[1] if len(sys.argv) > 1 else "original/install_panel.sh"
    dst = sys.argv[2] if len(sys.argv) > 2 else "extracted/install_panel.inner.sh"
    data = open(src, "rb").read()
    assert data[:4] == b"\x7fELF" and data[4] == 2 and data[0x12:0x14] == b"\x3e\x00", "not x86-64 ELF"

    def getb(vaddr, ln):
        o = file_off(vaddr)
        return bytearray(data[o:o + ln])

    c = Cipher()
    c.absorb(getb(0x602137, 0x100), 0x100)           # 0x401140
    strings = {}
    strings["expired_msg"] = c.xor(getb(0x6022A7, 0x41), 0x41)[:-1].decode("latin1")
    strings["expire_flag"] = c.xor(getb(0x613DDB, 1), 1)[0]
    strings["shell"] = c.xor(getb(0x613DDC, 0xA), 0xA)[:-1].decode()
    strings["shell_arg"] = c.xor(getb(0x613DE6, 3), 3)[:-1].decode()
    strings["reexec_fmt"] = c.xor(getb(0x613DEB, 0xF), 0xF)[:-1].decode()
    strings["flag_60226f"] = c.xor(getb(0x60226F, 1), 1)[0]
    msg1 = c.xor(getb(0x6022EB, 0x16), 0x16)          # "location has changed!"
    c.absorb(bytearray(msg1), 0x16)                    # 0x4011e4
    msg2 = c.xor(getb(0x60228D, 0x16), 0x16)
    assert msg1 == msg2, "location integrity string mismatch: %r vs %r" % (msg1, msg2)
    strings["location_msg"] = msg1[:-1].decode()
    strings["abnormal_msg"] = c.xor(getb(0x602318, 0x13), 0x13)[:-1].decode()
    # 重执行路径（二次运行）
    strings["flag_602288"] = c.xor(getb(0x602288, 1), 1)[0]   # 1 -> 不吸收 stat
    strings["flag_60232f"] = c.xor(getb(0x60232F, 1), 1)[0]
    payload = c.xor(getb(0x60406D, 0xEE68), 0xEE68)
    shell_msg = c.xor(getb(0x602302, 0x13), 0x13)
    c.absorb(bytearray(shell_msg), 0x13)
    shell_msg2 = c.xor(getb(0x602271, 0x13), 0x13)
    assert shell_msg == shell_msg2, "shell integrity string mismatch"
    strings["shell_msg"] = shell_msg[:-1].decode()

    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    with open(dst, "wb") as f:
        f.write(payload)
    print("== 解密得到的关键字符串 ==")
    for k, v in strings.items():
        print("  %-18s = %r" % (k, v))
    print("== 内层脚本 ==")
    print("  path   :", dst)
    print("  size   :", len(payload))
    print("  sha256 :", hashlib.sha256(payload).hexdigest())
    print("  head   :", payload[:40])


if __name__ == "__main__":
    main()
