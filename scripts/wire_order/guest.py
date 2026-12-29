"""Unicorn AArch64 guest loader and strict libc runtime for shipped libil2cpp.so."""

from __future__ import annotations

import contextlib, ctypes, mmap, re, shutil, struct, subprocess, tempfile
from pathlib import Path
from typing import Callable

from elftools.common.exceptions import ELFError
from elftools.elf.elffile import ELFFile
from elftools.elf.relocation import RelocationSection
from unicorn import UC_ARCH_ARM64, UC_HOOK_CODE, UC_HOOK_INTR, UC_MODE_ARM, UC_PROT_ALL, Uc, UcError
from unicorn import arm64_const as A

BASE, STOP = 0x10_0000_0000, 0x60_0000_0000
STUB, STUB_SIZE, NATIVE_OFF = 0x20_0000_0000, 0x10_0000, 0x8_0000
TRAP_LIMIT, STACK, STACK_SIZE = STUB + NATIVE_OFF, 0x30_0000_0000, 0x80_0000
ARENA, ARENA_SIZE = 0x40_0000_0000, 0x6000_0000
BRK_ADDR, LIM_ADDR, OOM_ADDR, ERRNO_ADDR = ARENA + 0x1000, ARENA + 0x1008, ARENA + 0x1010, ARENA + 0x1018
PHDR_INFO_ADDR, PHDR_NAME_ADDR = ARENA + 0x1040, ARENA + 0x1080
TP_INIT_ADDR, SF_ADDR, ARENA_START = ARENA + 0x4000, ARENA + 0x8000, ARENA + 0x10000
X_REGS = [A.UC_ARM64_REG_X0 + i for i in range(29)]
D_REGS = [A.UC_ARM64_REG_D0 + i for i in range(8)]
CONTEXT_REGS = (
    X_REGS + [A.UC_ARM64_REG_X29, A.UC_ARM64_REG_X30, A.UC_ARM64_REG_SP, A.UC_ARM64_REG_NZCV, A.UC_ARM64_REG_TPIDR_EL0]
    + [A.UC_ARM64_REG_Q0 + i for i in range(32)]
)
MASK64 = (1 << 64) - 1
R_AARCH64_ABS64, R_AARCH64_GLOB_DAT, R_AARCH64_JUMP_SLOT, R_AARCH64_RELATIVE = 257, 1025, 1026, 1027
KNOWN_DATA_SYMBOLS = frozenset({"__sF", "stderr", "stdout", "stdin"})
NATIVE_ALIASES = {
    "memcpy": "memmove", "__memcpy_chk": "memmove", "__memmove_chk": "memmove",
    "__memset_chk": "memset", "__strlen_chk": "strlen",
}
NOOP_FUNCS = frozenset(
    "free __cxa_atexit dlclose dladdr tzset setenv unsetenv getenv getauxval setjmp munmap mprotect "
    "madvise sched_yield sigfillset sigdelset sigemptyset sigaddset sem_init sem_destroy sem_post "
    "pthread_mutex_lock pthread_mutex_unlock pthread_mutex_init pthread_mutex_destroy "
    "pthread_mutex_trylock pthread_mutexattr_init pthread_mutexattr_settype pthread_mutexattr_destroy "
    "pthread_rwlock_init pthread_rwlock_destroy pthread_rwlock_rdlock pthread_rwlock_wrlock "
    "pthread_rwlock_unlock pthread_cond_init pthread_cond_destroy pthread_cond_signal "
    "pthread_cond_broadcast pthread_condattr_init pthread_condattr_setclock pthread_condattr_destroy "
    "pthread_getattr_np pthread_attr_init pthread_attr_destroy pthread_attr_setstacksize "
    "pthread_attr_setdetachstate pthread_detach pthread_setname_np pthread_kill pthread_sigmask".split()
)
HANDLER_ALIASES = {
    "lstat": "stat", "pthread_cond_timedwait": "pthread_cond_wait",
    "sem_wait": "pthread_cond_wait", "sem_timedwait": "pthread_cond_wait",
    "newlocale": "setlocale", "uselocale": "setlocale",
}
_SYSCONF = {39: 4096, 40: 4096, 96: 1, 97: 1, 98: 0x40000, 99: 0x20000}
_PRINTF_RE = re.compile(r"%(?:%|([-+ #0]*)(\*|\d+)?(?:\.(\*|\d+))?(hh|h|ll|l|z|j|t|q)?([diouxXcspfgeEG])|(.|$))")
_UNAME_BYTES = b"".join(x.ljust(65, b"\0") for x in (b"Linux", b"a", b"5.10", b"1", b"aarch64", b""))


def _signed(v: int, bits: int = 64) -> int:
    v &= (1 << bits) - 1
    return v - (1 << bits) if v >> (bits - 1) else v


class GuestError(Exception):
    """Infrastructure failure inside the Unicorn guest or ELF loader."""


def compile_guest_libc(source_path: Path | None = None) -> tuple[bytes, dict[str, int]]:
    """Compile guest_libc.c to freestanding AArch64 machine code with zero relocations."""
    if not (clang := shutil.which("clang")):
        raise GuestError("clang not found in PATH")
    if not (src := source_path or (Path(__file__).resolve().parent / "guest_libc.c")).is_file():
        raise GuestError(f"guest_libc source not found: {src}")
    with tempfile.TemporaryDirectory(prefix="wire_order_libc_") as tmpdir:
        obj = Path(tmpdir) / "guest_libc.o"
        cmd = [clang, "--target=aarch64-linux-gnu", "-O2", "-ffreestanding", "-fno-builtin", "-c", str(src), "-o", str(obj)]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise GuestError(f"clang failed compiling {src.name}: {proc.stderr.strip()}")
        try:
            with obj.open("rb") as f:
                elf = ELFFile(f)
                if elf.elfclass != 64 or not elf.little_endian or elf["e_machine"] != "EM_AARCH64":
                    raise GuestError("guest_libc.o is not little-endian AArch64 ELF64")
                for sec in elf.iter_sections():
                    has_rel = isinstance(sec, RelocationSection) and sec.num_relocations() > 0
                    has_data = sec.name in (".data", ".rodata", ".bss", ".data.rel.ro") and sec["sh_size"] > 0
                    if has_rel or has_data:
                        raise GuestError(f"guest_libc.o has forbidden relocations or data in {sec.name}")
                text_sec, symtab = elf.get_section_by_name(".text"), elf.get_section_by_name(".symtab")
                if text_sec is None or text_sec["sh_size"] == 0 or symtab is None:
                    raise GuestError("guest_libc.o missing .text or .symtab")
                if len(text_bytes := text_sec.data()) > STUB_SIZE - NATIVE_OFF:
                    raise GuestError(f"guest_libc.o .text too large ({len(text_bytes)} bytes)")
                symbols = {}
                for idx, sym in enumerate(symtab.iter_symbols()):
                    if idx and sym["st_shndx"] == "SHN_UNDEF" and sym.name:
                        raise GuestError(f"guest_libc.o has undefined symbol: {sym.name}")
                    if idx and sym.name.startswith("z_"):
                        symbols[sym.name[2:]] = int(sym["st_value"])
                if not symbols:
                    raise GuestError("guest_libc.o exported no z_* helper symbols")
                return text_bytes, symbols
        except GuestError:
            raise
        except (ELFError, OSError, ValueError, struct.error) as ex:
            raise GuestError(f"invalid guest_libc.o ELF: {ex}") from ex


class Guest:
    """AArch64 Unicorn guest with strict libc trapping and cooperative threading."""

    def __init__(self, so_path: str | Path | None, metadata_path: str | Path | None,
                 *, log: bool = False, run_init: bool = True, arena_size: int = ARENA_SIZE) -> None:
        self.log, self.arena_size = log, arena_size
        self.buf, self.keep, self.err = None, None, None
        self.meta = Path(metadata_path).read_bytes() if metadata_path is not None else b""
        self.exp, self.imp, self.files = {}, {}, {}
        self._trap_cursor, self.fd, self.cur, self.switches = STUB + 16, 10, 0, 0
        self.threads: list[dict] = [{"tp": TP_INIT_ADDR, "regs": None, "pc": 0}]
        self.sp, self.errno = STACK + STACK_SIZE - 0x10000, ERRNO_ADDR
        uc = self.uc = Uc(UC_ARCH_ARM64, UC_MODE_ARM)
        with contextlib.suppress(Exception): uc.ctl_set_cpu_model(A.UC_CPU_ARM64_MAX)
        for addr, sz in ((STUB, STUB_SIZE), (STACK, STACK_SIZE), (STOP, 0x1000), (ARENA, self.arena_size)):
            uc.mem_map(addr, sz)
        self.wr(BRK_ADDR, struct.pack("<6Q", ARENA_START, ARENA + self.arena_size, 0, 0, 1, 0))
        self.wr(PHDR_NAME_ADDR, b"libil2cpp.so\0")
        self._set_phdr(0, 0)
        self._locale_c = self.cstr("C")
        text_bytes, nat_offsets = compile_guest_libc()
        uc.mem_write(STUB + NATIVE_OFF, text_bytes)
        self.native = {nm: STUB + NATIVE_OFF + off for nm, off in nat_offsets.items()}
        self.native.update({k: self.native[v] for k, v in NATIVE_ALIASES.items()})
        self.native.update({nm: self.native["ret0"] for nm in NOOP_FUNCS})
        self.handlers: dict[str, Callable] = {a[2:]: getattr(self, a) for a in dir(self) if a.startswith("c_")}
        self.handlers.update({
            "fopen": lambda *_: self._enoent(0), "opendir": lambda *_: self._enoent(0),
            "access": lambda *_: self._enoent(), "readlink": lambda *_: self._enoent(),
            "getcwd": lambda d, *_: (self.wr(d, b"/\0"), d)[1],
            "close": lambda fd, *_: (self.files.pop(_signed(fd, 32), None), 0)[1],
            "setlocale": lambda *_: self._locale_c, "__ctype_get_mb_cur_max": lambda *_: 1,
            "__system_property_get": lambda _n, d, *_: (self.wr(d, b"\0"), 0)[1],
            "sem_getvalue": lambda _s, out, *_: (self.w32(out, 0), 0)[1],
            "pthread_cond_wait": lambda *_: self._block(),
            "pthread_attr_getstack": lambda _a, b, s, *_: (self.w64(b, STACK), self.w64(s, STACK_SIZE), 0)[2],
            "snprintf": lambda d, n, f, *_: self._wbuf(d, n, self._fmt(f, start_x=3)),
            "sprintf": lambda d, f, *_: self._wbuf(d, 1 << 20, self._fmt(f, start_x=2)),
            "vsnprintf": lambda d, n, f, ap, *_: self._wbuf(d, n, self._fmt(f, ap=ap)),
            "__vsnprintf_chk": lambda d, n, _fl, _sl, f, ap, *_: self._wbuf(d, n, self._fmt(f, ap=ap)),
            "__android_log_print": lambda _p, _t, f, *_: (self._fmt(f, start_x=3) if self.log else None, 0)[1],
            "fprintf": lambda _fp, f, *_: (self._fmt(f, start_x=2) if self.log else None, 0)[1],
            "uname": lambda d, *_: (self.wr(d, _UNAME_BYTES), 0)[1],
            "sigaction": lambda _s, _a, old, *_: (self.wr(old, bytes(32)) if old else None, 0)[1],
            "abort": lambda *_: self._fail(f"guest abort lr={uc.reg_read(A.UC_ARM64_REG_LR) - BASE:#x}"),
            "__stack_chk_fail": lambda *_: self._fail("guest stack smash detected"),
        })
        self.handlers.update({k: self.handlers[v] for k, v in HANDLER_ALIASES.items()})
        uc.reg_write(A.UC_ARM64_REG_CPACR_EL1, 3 << 20)
        uc.reg_write(A.UC_ARM64_REG_TPIDR_EL0, TP_INIT_ADDR)
        self.w64(TP_INIT_ADDR + 0x28, 0x1122334455667700)
        uc.hook_add(UC_HOOK_CODE, self._on_stub, None, STUB, TRAP_LIMIT - 1)
        uc.hook_add(UC_HOOK_INTR, self._on_intr)
        if so_path is not None:
            self._load_elf(Path(so_path), run_init=run_init)

    @classmethod
    def create_standalone(cls, *, arena_size: int = 0x200_0000) -> Guest:
        return cls(None, None, run_init=False, arena_size=arena_size)
    def __enter__(self) -> Guest: return self
    def __exit__(self, *_exc) -> None: self.close()
    def _fail(self, msg: str) -> int: raise GuestError(msg)
    def _set_phdr(self, phoff: int, phnum: int) -> None:
        self.wr(PHDR_INFO_ADDR, struct.pack("<4Q", BASE, PHDR_NAME_ADDR, BASE + phoff, phnum))
    def close(self) -> None:
        if self.buf is not None:
            self.keep = None
            with contextlib.suppress(Exception): self.buf.close()
            self.buf = None
    def alloc_trap(self, name: str, handler: Callable | None = None) -> int:
        if (addr := self._trap_cursor) + 16 > TRAP_LIMIT:
            raise GuestError("stub trap table exhausted")
        self._trap_cursor += 16
        self.imp[addr] = name
        if handler is not None: self.handlers[name] = handler
        return addr

    def _load_elf(self, so_path: Path, *, run_init: bool) -> None:
        init_range: tuple[int, int] | None = None
        try:
            with so_path.open("rb") as f:
                elf = ELFFile(f)
                if elf.elfclass != 64 or not elf.little_endian or elf["e_machine"] != "EM_AARCH64":
                    raise GuestError(f"{so_path} is not a little-endian AArch64 ELF64 binary")
                if not (segs := [s for s in elf.iter_segments() if s["p_type"] == "PT_LOAD"]):
                    raise GuestError(f"{so_path} has no PT_LOAD segments")
                size = (max(s["p_vaddr"] + s["p_memsz"] for s in segs) + 0xFFFF) & ~0xFFFF
                self.buf = mmap.mmap(-1, size)
                for seg in segs:
                    f.seek(seg["p_offset"])
                    if len(chunk := f.read(seg["p_filesz"])) != seg["p_filesz"]:
                        raise GuestError(f"Truncated PT_LOAD segment in {so_path}")
                    self.buf[seg["p_vaddr"] : seg["p_vaddr"] + seg["p_filesz"]] = chunk
                if (dynsym := elf.get_section_by_name(".dynsym")) is None:
                    raise GuestError(f"{so_path} missing .dynsym")
                syms = [(s.name, int(s["st_value"]), s["st_shndx"], s["st_info"]["type"]) for s in dynsym.iter_symbols()]
                self.exp = {nm: BASE + val for nm, val, shndx, _ in syms if shndx != "SHN_UNDEF" and nm}
                self.keep = (ctypes.c_char * size).from_buffer(self.buf)
                self.uc.mem_map_ptr(BASE, size, UC_PROT_ALL, ctypes.addressof(self.keep))
                pack64, undef_traps = struct.Struct("<Q").pack_into, {}
                for sec_name in (".rela.dyn", ".rela.plt"):
                    if (sec := elf.get_section_by_name(sec_name)) is None:
                        continue
                    for off, info, add in struct.iter_unpack("<QQq", sec.data()):
                        rtype, sym_idx = info & 0xFFFFFFFF, info >> 32
                        if rtype == R_AARCH64_RELATIVE:
                            addr = BASE + add
                        elif rtype in (R_AARCH64_ABS64, R_AARCH64_GLOB_DAT, R_AARCH64_JUMP_SLOT):
                            nm, val, shndx, stype = syms[sym_idx]
                            if shndx != "SHN_UNDEF":
                                addr = BASE + val + add
                            elif nm in KNOWN_DATA_SYMBOLS:
                                addr = SF_ADDR
                            elif stype == "STT_OBJECT":
                                raise GuestError(f"Unknown undefined data symbol: {nm}")
                            else:
                                addr = self.native.get(nm) or undef_traps.setdefault(nm, self.alloc_trap(nm))
                        else:
                            raise GuestError(f"Unsupported relocation type {rtype}")
                        pack64(self.buf, off, addr & MASK64)
                self._set_phdr(int(elf["e_phoff"]), int(elf["e_phnum"]))
                if run_init and (ia := elf.get_section_by_name(".init_array")) is not None:
                    init_range = (int(ia["sh_addr"]), int(ia["sh_addr"] + ia["sh_size"]))
        except GuestError:
            raise
        except (ELFError, OSError, ValueError, IndexError, struct.error) as ex:
            raise GuestError(f"Invalid ELF binary {so_path}: {ex}") from ex
        for q in range(*(init_range or (0, 0)), 8):
            if (fn_ptr := self.r64(BASE + q)) and fn_ptr != MASK64: self.callp(fn_ptr)

    def rd(self, addr: int, n: int) -> bytes: return bytes(self.uc.mem_read(addr, n))
    def wr(self, addr: int, data: bytes | bytearray) -> None: self.uc.mem_write(addr, bytes(data))
    def r64(self, addr: int) -> int: return struct.unpack("<Q", self.uc.mem_read(addr, 8))[0]
    def r32(self, addr: int) -> int: return struct.unpack("<i", self.uc.mem_read(addr, 4))[0]
    def w64(self, addr: int, val: int) -> None: self.uc.mem_write(addr, struct.pack("<Q", val & MASK64))
    def w32(self, addr: int, val: int) -> None: self.uc.mem_write(addr, struct.pack("<I", val & 0xFFFFFFFF))
    def cs(self, addr: int, limit: int = 1 << 20) -> bytes:
        out, cur = bytearray(), addr
        while len(out) < limit:
            chunk = self.rd(cur, min(0x1000 - (cur & 0xFFF), limit - len(out)))
            if (nul := chunk.find(b"\0")) >= 0: return bytes(out + chunk[:nul])
            out.extend(chunk)
            cur += len(chunk)
        return bytes(out)
    def malloc(self, n: int, align: int = 16) -> int:
        align, brk, lim, sz = max(align, 16), self.r64(BRK_ADDR), self.r64(LIM_ADDR), max(n, 16)
        addr = (brk + 16 + align - 1) & ~(align - 1)
        if addr < brk or sz > lim or addr > lim - sz: raise GuestError("arena exhausted")
        self.w64(addr - 8, n)
        self.w64(BRK_ADDR, addr + sz)
        return addr
    def cstr(self, text: str) -> int:
        raw = text.encode("utf-8") + b"\0"
        addr = self.malloc(len(raw))
        self.wr(addr, raw)
        return addr
    def _on_intr(self, uc: Uc, intno: int, _user) -> None:
        self.err = f"Unexpected guest interrupt/svc intno={intno} pc={uc.reg_read(A.UC_ARM64_REG_PC) - BASE:#x}"
        uc.emu_stop()
    def _block(self) -> str:
        uc = self.uc
        self.switches += 1
        if self.switches > 20000: raise GuestError("deadlock: all guest threads waiting")
        uc.reg_write(X_REGS[0], 0)
        cur_th = self.threads[self.cur]
        cur_th["regs"], cur_th["pc"] = [uc.reg_read(r) for r in CONTEXT_REGS], uc.reg_read(A.UC_ARM64_REG_LR)
        self.cur = (self.cur + 1) % len(self.threads)
        nxt = self.threads[self.cur]
        for reg, val in zip(CONTEXT_REGS, nxt["regs"]): uc.reg_write(reg, val)
        uc.reg_write(A.UC_ARM64_REG_PC, nxt["pc"])
        return "jump"

    def callp(self, fn_ptr: int, *args: int, count: int = 0) -> int:
        uc = self.uc
        uc.reg_write(A.UC_ARM64_REG_SP, self.sp)
        uc.reg_write(A.UC_ARM64_REG_LR, STOP)
        for i, val in enumerate(args): uc.reg_write(X_REGS[i], val & MASK64)
        self.err, self.switches = None, 0
        try:
            uc.emu_start(fn_ptr, STOP, count=count)
        except UcError as ex:
            if self.r64(OOM_ADDR): raise GuestError("arena exhausted") from ex
            pc, lr = uc.reg_read(A.UC_ARM64_REG_PC), uc.reg_read(A.UC_ARM64_REG_LR)
            raise GuestError(f"{ex} pc={pc - BASE:#x} lr={lr - BASE:#x} {self.err or ''}".strip()) from ex
        if self.err: raise GuestError(self.err)
        if (pc := uc.reg_read(A.UC_ARM64_REG_PC)) != STOP:
            raise GuestError(f"stopped early pc={pc - BASE:#x} lr={uc.reg_read(A.UC_ARM64_REG_LR) - BASE:#x}")
        return uc.reg_read(X_REGS[0])
    def api(self, name: str, *args: int | str) -> int:
        if (sym := "il2cpp_" + name) not in self.exp: raise GuestError(f"missing exported symbol: {sym}")
        return self.callp(self.exp[sym], *(self.cstr(v) if isinstance(v, str) else v for v in args))

    def _on_stub(self, uc: Uc, addr: int, _size: int, _user) -> None:
        nm = self.imp.get(addr)
        if (handler := self.handlers.get(nm) if nm is not None else None) is None:
            self.err = f"jump to unregistered stub address {addr:#x}" if nm is None else f"Unimplemented libc symbol: {nm}"
            uc.emu_stop()
            return
        try:
            res = handler(*(uc.reg_read(r) for r in X_REGS[:8]))
        except Exception as ex:
            self.err = f"{nm}: {ex}"
            uc.emu_stop()
            return
        if res != "jump":
            if res is not None: uc.reg_write(X_REGS[0], int(res) & MASK64)
            uc.reg_write(A.UC_ARM64_REG_PC, uc.reg_read(A.UC_ARM64_REG_LR))

    def _fmt(self, fmt_ptr: int, *, start_x: int | None = None, ap: int | None = None) -> bytes:
        st = [start_x or 0, 0, self.uc.reg_read(A.UC_ARM64_REG_SP)]
        def arg(dbl: bool = False) -> int:
            if ap is not None:
                o_off, b_off, step = (28, 16, 16) if dbl else (24, 8, 8)
                if (off := self.r32(ap + o_off)) < 0:
                    self.w32(ap + o_off, off + step)
                    return self.r64(self.r64(ap + b_off) + off)
                p = self.r64(ap)
                self.w64(ap, p + 8)
                return self.r64(p)
            if st[int(dbl)] < 8:
                st[int(dbl)] += 1
                return self.uc.reg_read((D_REGS if dbl else X_REGS)[st[int(dbl)] - 1])
            v = self.r64(st[2])
            st[2] += 8
            return v
        text, out, pos = self.cs(fmt_ptr).decode("latin1"), [], 0
        for m in _PRINTF_RE.finditer(text):
            out.append(text[pos : m.start()])
            pos = m.end()
            fl, wd, pr, ln, sp, bad = m.groups()
            if bad is not None: raise GuestError(f"Unsupported printf conversion: {m.group(0)!r}")
            if sp is None:
                out.append("%")
                continue
            w = str(_signed(arg(), 32)) if wd == "*" else (wd or "")
            p = f".{_signed(arg(), 32)}" if pr == "*" else (f".{pr}" if pr is not None else "")
            if sp in "fgeEG":
                out.append(f"%{fl}{w}{p}{sp}" % struct.unpack("<d", struct.pack("<Q", arg(True)))[0])
            elif sp == "s":
                out.append(f"%{fl}{w}{p}s" % (self.cs(v).decode("latin1") if (v := arg()) else "(null)"))
            elif sp in "cp":
                out.append(chr(arg() & 0xFF) if sp == "c" else hex(arg()))
            else:
                val, bits = arg(), (64 if ln in ("l", "ll", "z", "j", "t", "q") else 32)
                v = _signed(val, bits) if sp in "di" else (val & ((1 << bits) - 1))
                out.append(f"%{fl}{w}{p}{'d' if sp in 'diu' else sp}" % v)
        return ("".join(out) + text[pos:]).encode("latin1")

    def _wbuf(self, dst: int, n: int, data: bytes) -> int:
        if n: self.wr(dst, data[: n - 1] + b"\0")
        return len(data)
    def _enoent(self, ret: int = -1, code: int = 2) -> int:
        self.w32(self.errno, code)
        return ret
    def _wstat(self, dst: int, size: int) -> int:
        buf = bytearray(128)
        struct.pack_into("<I", buf, 16, 0o100644)
        struct.pack_into("<qi", buf, 48, size, 4096)
        self.wr(dst, buf)
        return 0
    def c_sysconf(self, n: int, *_) -> int:
        return _SYSCONF[n & 0xFFFF] if (n & 0xFFFF) in _SYSCONF else self._fail(f"Unsupported sysconf: {n}")
    def c_stat(self, p: int, d: int, *_) -> int:
        return self._wstat(d, len(self.meta)) if self.cs(p).endswith(b"global-metadata.dat") else self._enoent()
    def c_fstat(self, fd: int, d: int, *_) -> int:
        return self._wstat(d, len(self.files[s][0])) if (s := _signed(fd, 32)) in self.files else self._enoent(-1, 9)
    def c_open(self, path_ptr: int, *_) -> int:
        if not self.cs(path_ptr).endswith(b"global-metadata.dat"): return self._enoent()
        self.fd += 1
        self.files[self.fd] = [self.meta, 0]
        return self.fd
    def c_dup(self, fd: int, *_) -> int:
        if (sfd := _signed(fd, 32)) not in self.files: return self._enoent(-1, 9)
        self.fd += 1
        self.files[self.fd] = list(self.files[sfd])
        return self.fd
    def c_lseek(self, fd: int, off: int, whence: int, *_) -> int:
        if (entry := self.files.get(_signed(fd, 32))) is None: return self._enoent(-1, 9)
        entry[1] = (0, entry[1], len(entry[0]))[whence & 3] + _signed(off)
        return entry[1]
    def c_read(self, fd: int, dst: int, n: int, *_) -> int:
        if not (entry := self.files.get(_signed(fd, 32))): return 0
        if chunk := entry[0][entry[1] : entry[1] + n]:
            self.wr(dst, chunk)
            entry[1] += len(chunk)
        return len(chunk)
    def c_mmap(self, _addr: int, n: int, _p: int, _f: int, fd: int, off: int, *_) -> int:
        ptr = self.malloc((n + 0xFFF) & ~0xFFF, 0x10000)
        if (entry := self.files.get(_signed(fd, 32))) is not None: self.wr(ptr, entry[0][off : off + n])
        return ptr
    def c_pthread_create(self, tid_out: int, _attr: int, fn: int, arg: int, *_) -> int:
        tp, st = self.malloc(0x3000) + 0x1000, self.malloc(0x40000, 4096)
        self.w64(tp + 0x28, 0x1122334455667700)
        regs = [0] * len(CONTEXT_REGS)
        regs[0], regs[30], regs[31], regs[33] = arg, STOP + 0x800, st + 0x3F000, tp
        self.threads.append({"tp": tp, "regs": regs, "pc": fn})
        self.w64(tid_out, tp)
        return 0
    def c_syscall(self, num: int, a1: int = 0, a2: int = 0, a3: int = 0, a4: int = 0, a5: int = 0, a6: int = 0, *_) -> int | str:
        if num == 98: return self._block() if (a2 & 0x7F) in (0, 9) else 1
        if num == 178: return 4242 + self.cur
        if num == 270:
            if a1 != 4242 or a3 != 1 or a5 != 1 or a6 != 0:
                raise GuestError(f"Unsupported process_vm_readv: pid={a1} liov={a3} riov={a5} flags={a6}")
            lb, ll, rb, rl = self.r64(a2), self.r64(a2 + 8), self.r64(a4), self.r64(a4 + 8)
            try:
                if n := min(ll, rl): self.wr(lb, self.rd(rb, n))
                return n
            except UcError:
                return self._enoent(-1, 14)
        raise GuestError(f"Unsupported guest syscall number: {num}")
