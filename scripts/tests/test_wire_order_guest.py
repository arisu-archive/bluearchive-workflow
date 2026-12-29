"""Offline tests for Unicorn AArch64 guest, freestanding guest_libc.c, mini-ELF, and traps."""

from __future__ import annotations

import json
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.wire_order.guest import (
    BASE,
    Guest,
    GuestError,
    R_AARCH64_GLOB_DAT,
    R_AARCH64_JUMP_SLOT,
    R_AARCH64_RELATIVE,
    compile_guest_libc,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _build_mini_elf(path: Path, *, mode: str = "full") -> None:
    """Build a minimal valid little-endian AArch64 ELF64 shared object."""
    buf = bytearray(0x1000)

    def pack_sh(idx: int, *vals: int) -> None:
        struct.pack_into("<IIQQQQIIQQ", buf, 0x800 + idx * 64, *vals)

    if mode == "undef_obj":
        dynstr = b"\0unknown_extern_data_sym\0"
        dynsym = struct.pack("<IBBHQQ", 0, 0, 0, 0, 0, 0) + struct.pack("<IBBHQQ", 1, 0x11, 0, 0, 0, 8)
        rela_dyn = struct.pack("<QQq", 0x500, (1 << 32) | R_AARCH64_GLOB_DAT, 0)
        rela_plt = b""
    else:
        # 0x400 call_strlen: ldr x16, .+0x100 (0x500); br x16
        # 0x410 call_unimpl: ldr x16, .+0xf8  (0x508); br x16
        # 0x420 read_rel:    ldr x0,  .+0xf0  (0x510); ret
        # 0x480 "hello\0"
        struct.pack_into("<2I", buf, 0x400, 0x58000810, 0xD61F0200)
        struct.pack_into("<2I", buf, 0x410, 0x580007D0, 0xD61F0200)
        struct.pack_into("<2I", buf, 0x420, 0x58000780, 0xD65F03C0)
        buf[0x480:0x486] = b"hello\0"
        names = [b"", b"call_strlen", b"call_unimpl", b"read_rel", b"strlen", b"unimplemented_sentinel_fn"]
        dynstr, offs = bytearray(), []
        for nm in names:
            offs.append(len(dynstr))
            dynstr.extend(nm + b"\0")
        dynsym = (
            struct.pack("<IBBHQQ", 0, 0, 0, 0, 0, 0)
            + struct.pack("<IBBHQQ", offs[1], 0x12, 0, 1, 0x400, 8)
            + struct.pack("<IBBHQQ", offs[2], 0x12, 0, 1, 0x410, 8)
            + struct.pack("<IBBHQQ", offs[3], 0x12, 0, 1, 0x420, 8)
            + struct.pack("<IBBHQQ", offs[4], 0x12, 0, 0, 0, 0)
            + struct.pack("<IBBHQQ", offs[5], 0x12, 0, 0, 0, 0)
        )
        rela_dyn = struct.pack("<QQq", 0x510, R_AARCH64_RELATIVE, 0x480)
        rela_plt = (
            struct.pack("<QQq", 0x500, (4 << 32) | R_AARCH64_JUMP_SLOT, 0)
            + struct.pack("<QQq", 0x508, (5 << 32) | R_AARCH64_JUMP_SLOT, 0)
        )

    buf[0x100 : 0x100 + len(dynstr)] = dynstr
    buf[0x200 : 0x200 + len(dynsym)] = dynsym
    buf[0x300 : 0x300 + len(rela_dyn)] = rela_dyn
    buf[0x360 : 0x360 + len(rela_plt)] = rela_plt
    sh_names = [b"", b".text", b".dynstr", b".dynsym", b".rela.dyn", b".rela.plt", b".shstrtab"]
    shstr, sh_offs = bytearray(), []
    for nm in sh_names:
        sh_offs.append(len(shstr))
        shstr.extend(nm + b"\0")
    buf[0x600 : 0x600 + len(shstr)] = shstr

    ehdr = (b"\x7fELF\x02\x01\x01" + bytes(9), 3, 183, 1, 0, 64, 0x800, 0, 64, 56, 1, 64, 7, 6)
    struct.pack_into("<16sHHIQQQIHHHHHH", buf, 0, *ehdr)
    struct.pack_into("<IIQQQQQQ", buf, 64, 1, 7, 0, 0, 0, 0x600, 0x600, 0x1000)
    pack_sh(0, sh_offs[0], 0, 0, 0, 0, 0, 0, 0, 0, 0)
    pack_sh(1, sh_offs[1], 1, 6, 0x400, 0x400, 0x120, 0, 0, 16, 0)
    pack_sh(2, sh_offs[2], 3, 2, 0x100, 0x100, len(dynstr), 0, 0, 1, 0)
    pack_sh(3, sh_offs[3], 11, 2, 0x200, 0x200, len(dynsym), 2, 1, 8, 24)
    pack_sh(4, sh_offs[4], 4, 2, 0x300, 0x300, len(rela_dyn), 3, 0, 8, 24)
    pack_sh(5, sh_offs[5], 4, 2, 0x360, 0x360, len(rela_plt), 3, 0, 8, 24)
    pack_sh(6, sh_offs[6], 3, 0, 0, 0x600, len(shstr), 0, 0, 1, 0)
    path.write_bytes(bytes(buf))


class TestGuestRuntime(unittest.TestCase):
    def test_compile_guest_libc_zero_relocations_and_symbols(self) -> None:
        text, syms = compile_guest_libc()
        self.assertGreater(len(text), 64)
        required = (
            "ret0", "malloc", "calloc", "realloc", "memalign", "posix_memalign",
            "memset", "memmove", "memcmp", "memchr", "strlen", "strcmp", "strncmp",
            "strcpy", "strncpy", "strlcpy", "strdup", "strchr", "strrchr", "strstr",
            "bsearch", "__errno", "pthread_self", "pthread_equal", "pthread_key_create",
            "pthread_getspecific", "pthread_setspecific", "pthread_once", "dl_iterate_phdr",
            "clock", "clock_gettime", "clock_getres", "gettimeofday", "time", "getpid", "getpagesize",
        )
        for nm in required:
            self.assertIn(nm, syms)
        self.assertNotIn("qsort", syms)

    def test_native_c_helpers_behavior(self) -> None:
        with Guest.create_standalone() as g:
            buf, src = g.malloc(64), bytes(range(1, 33))
            g.wr(buf, src)
            self.assertEqual(g.callp(g.native["memmove"], buf + 8, buf, 24), buf + 8)
            self.assertEqual(g.rd(buf, 32), src[:8] + src[:24])
            g.wr(buf, src)
            self.assertEqual(g.callp(g.native["memmove"], buf, buf + 8, 24), buf)
            self.assertEqual(g.rd(buf, 32), src[8:32] + src[24:32])

            out = g.malloc(8)
            for al in (16, 64, 4096):
                g.w64(out, 0)
                self.assertEqual(g.callp(g.native["posix_memalign"], out, al, 128), 0)
                ptr = g.r64(out)
                self.assertNotEqual(ptr, 0)
                self.assertEqual(ptr % al, 0)
            self.assertEqual(g.callp(g.native["posix_memalign"], out, 24, 64), 22)

            cmp_addr = g.malloc(16)
            g.wr(cmp_addr, struct.pack("<4I", 0xB9400000, 0xB9400021, 0x4B010000, 0xD65F03C0))
            vals = [1, 3, 7, 15, 28, 42, 99]
            arr, key = g.malloc(4 * len(vals)), g.malloc(4)
            g.wr(arr, struct.pack(f"<{len(vals)}i", *vals))
            g.w32(key, 15)
            self.assertEqual(g.callp(g.native["bsearch"], key, arr, len(vals), 4, cmp_addr), arr + 12)
            g.w32(key, 16)
            self.assertEqual(g.callp(g.native["bsearch"], key, arr, len(vals), 4, cmp_addr), 0)

            s_ptr = g.cstr("alpha/beta/alpha")
            self.assertEqual(g.callp(g.native["strchr"], s_ptr, ord("/")), s_ptr + 5)
            self.assertEqual(g.callp(g.native["strrchr"], s_ptr, ord("/")), s_ptr + 10)
            self.assertEqual(g.callp(g.native["strstr"], s_ptr, g.cstr("beta")), s_ptr + 6)
            dst = g.malloc(16)
            self.assertEqual(g.callp(g.native["strlcpy"], dst, g.cstr("abcdef"), 4), 6)
            self.assertEqual(g.cs(dst), b"abc")
            g.callp(g.native["strncpy"], dst, g.cstr("hi"), 5)
            self.assertEqual(g.rd(dst, 5), b"hi\0\0\0")

            kptr = g.malloc(4)
            self.assertEqual(g.callp(g.native["pthread_key_create"], kptr, 0), 0)
            k = g.r32(kptr)
            self.assertEqual(g.callp(g.native["pthread_setspecific"], k, 0xCAFE), 0)
            self.assertEqual(g.callp(g.native["pthread_getspecific"], k), 0xCAFE)

            cnt, ctrl = g.malloc(8), g.malloc(4)
            g.w64(cnt, 0)
            g.w32(ctrl, 0)
            cb = g.alloc_trap("once_cb", lambda *_: (g.w64(cnt, g.r64(cnt) + 1), 0)[1])
            self.assertEqual(g.callp(g.native["pthread_once"], ctrl, cb), 0)
            self.assertEqual(g.callp(g.native["pthread_once"], ctrl, cb), 0)
            self.assertEqual(g.r64(cnt), 1)
            self.assertEqual(g.callp(g.native["__errno"]), g.errno)
            ts = g.malloc(16)
            self.assertEqual(g.callp(g.native["clock_gettime"], 1, ts), 0)
            self.assertEqual(g.r64(ts), 1_700_000_000)

    def test_mini_elf_load_relocate_call_and_named_traps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            so = Path(tmp) / "mini.so"
            _build_mini_elf(so, mode="full")
            with Guest(so, None, run_init=False, arena_size=0x100_0000) as g:
                hello_ptr = g.callp(g.exp["read_rel"])
                self.assertEqual(hello_ptr, BASE + 0x480)
                self.assertEqual(g.cs(hello_ptr), b"hello")
                self.assertEqual(g.callp(g.exp["call_strlen"], hello_ptr), 5)
                seen: list[tuple[int, int]] = []
                cb = g.alloc_trap(
                    "phdr_cb", lambda info, sz, _d, *_: (seen.append((g.r64(info), g.r64(info + 24))), 7)[1]
                )
                self.assertEqual(g.callp(g.native["dl_iterate_phdr"], cb, 0), 7)
                self.assertEqual(seen, [(BASE, 1)])
                with self.assertRaises(GuestError) as ctx:
                    g.callp(g.exp["call_unimpl"])
                self.assertIn("unimplemented_sentinel_fn", str(ctx.exception))

            bad_so = Path(tmp) / "bad_data.so"
            _build_mini_elf(bad_so, mode="undef_obj")
            with self.assertRaises(GuestError) as ctx:
                Guest(bad_so, None, run_init=False, arena_size=0x100_0000)
            self.assertIn("unknown_extern_data_sym", str(ctx.exception))

    def test_strict_fail_closed_traps_dup_printf_and_syscalls(self) -> None:
        with Guest.create_standalone(arena_size=0x10_0000) as g:
            with self.assertRaises(GuestError) as ctx:
                g.callp(g.native["malloc"], 0x20_0000)
            self.assertIn("arena exhausted", str(ctx.exception))

        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "global-metadata.dat"
            meta.write_bytes(b"META12345678")
            with Guest(None, meta, run_init=False, arena_size=0x200_0000) as g:
                # dup preserves readable metadata fd after closing original; invalid fd sets EBADF (9)
                t_open, t_dup = g.alloc_trap("open"), g.alloc_trap("dup")
                t_read, t_close = g.alloc_trap("read"), g.alloc_trap("close")
                fd1 = g.callp(t_open, g.cstr("/data/global-metadata.dat"), 0)
                fd2 = g.callp(t_dup, fd1)
                self.assertNotEqual(fd2, fd1)
                self.assertEqual(g.callp(t_close, fd1), 0)
                rbuf = g.malloc(16)
                self.assertEqual(g.callp(t_read, fd2, rbuf, 8), 8)
                self.assertEqual(g.rd(rbuf, 8), b"META1234")
                self.assertEqual(g.callp(t_close, fd2), 0)
                g.w32(g.errno, 0)
                self.assertEqual(g.callp(t_dup, 999), (1 << 64) - 1)
                self.assertEqual(g.r32(g.errno), 9)

                # snprintf unsigned/hex/octal regression & unknown conversion trap
                sn, pbuf = g.alloc_trap("snprintf"), g.malloc(64)
                self.assertEqual(g.callp(sn, pbuf, 64, g.cstr("%08X"), 0xBEEF), 8)
                self.assertEqual(g.cs(pbuf), b"0000BEEF")
                n = g.callp(sn, pbuf, 64, g.cstr("%d %u %x %o %d"), -1, 42, 0x2A, 0o52, 7)
                self.assertEqual((n, g.cs(pbuf)), (13, b"-1 42 2a 52 7"))
                with self.assertRaises(GuestError):
                    g.callp(sn, pbuf, 64, g.cstr("%q"))

                # Bare svc #0 and unknown sysconf fail closed
                svc_code = g.malloc(16)
                g.wr(svc_code, struct.pack("<2I", 0xD4000001, 0xD65F03C0))
                with self.assertRaises(GuestError) as ctx:
                    g.callp(svc_code)
                self.assertIn("svc", str(ctx.exception).lower())
                with self.assertRaises(GuestError):
                    g.callp(g.alloc_trap("sysconf"), 777)

                # process_vm_readv: valid copy, EFAULT on unmapped remote, bad shape & unknown syscall trap
                sc = g.alloc_trap("syscall")
                src, dst, liov, riov = g.malloc(16), g.malloc(16), g.malloc(16), g.malloc(16)
                g.wr(src, b"ABCDEFGH12345678")
                g.wr(liov, struct.pack("<2Q", dst, 8))
                g.wr(riov, struct.pack("<2Q", src, 8))
                self.assertEqual(g.callp(sc, 270, 4242, liov, 1, riov, 1, 0), 8)
                self.assertEqual(g.rd(dst, 8), b"ABCDEFGH")
                g.w64(riov, 0x1000)
                self.assertEqual(g.callp(sc, 270, 4242, liov, 1, riov, 1, 0), (1 << 64) - 1)
                with self.assertRaises(GuestError):
                    g.callp(sc, 270, 4242, liov, 2, riov, 1, 0)
                with self.assertRaises(GuestError) as ctx:
                    g.callp(sc, 999)
                self.assertIn("999", str(ctx.exception))

    def test_empty_and_truncated_elf_write_failure_report_without_traceback(self) -> None:
        trunc_hdr = bytearray(64)
        ehdr = (b"\x7fELF\x02\x01\x01" + bytes(9), 3, 183, 1, 0, 64, 0x600, 0, 64, 56, 2, 64, 4, 0)
        struct.pack_into("<16sHHIQQQIHHHHHH", trunc_hdr, 0, *ehdr)
        for label, payload in (("empty", b""), ("truncated_hdr", bytes(trunc_hdr))):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "DiffableCs" / "Sample"
                root.mkdir(parents=True)
                (root / "Obj.cs").write_bytes(
                    b"// Image 0: Sample.dll - Assembly: Sample, Version=0.0.0.0\n"
                    b"namespace Demo\n{\n\t[MemoryPackable(GenerateType.Object)]\n"
                    b"\tpublic class Obj // TypeDefIndex: 1\n\t{\n\t\tpublic int X; // 0x10\n\t}\n}\n"
                )
                so, meta, rep = Path(tmp) / "bad.so", Path(tmp) / "meta.dat", Path(tmp) / "wire-order.json"
                so.write_bytes(payload)
                meta.write_bytes(b"\x00" * 16)
                with self.assertRaises(GuestError):
                    Guest(so, meta, run_init=False, arena_size=0x100_0000)
                cmd = [
                    sys.executable, "-B", str(REPO_ROOT / "scripts" / "wire_order"),
                    "--binary", str(so), "--metadata", str(meta),
                    "--cs", str(Path(tmp) / "DiffableCs"), "--report", str(rep),
                ]
                proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
                self.assertNotEqual(proc.returncode, 0)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertIn("::error::", proc.stderr)
                parsed = json.loads(rep.read_text(encoding="utf-8"))
                self.assertEqual(parsed["summary"]["failed"], 1)
                self.assertTrue(parsed.get("errors"))


if __name__ == "__main__":
    unittest.main()
