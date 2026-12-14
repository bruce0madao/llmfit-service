#!/usr/bin/env python3
"""
llmfit-service — LLM Hardware Compatibility & Optimization Analyzer (free tier)
================================================================================
Zero-dependency, stdlib-only. Runs on Windows / Linux / macOS with no install.

WHAT IT DOES
  Detects your CPU, core count, RAM, and GPU, then tells you which open-source
  LLMs will actually run on this machine, at what quantization, and with what
  context window — plus a free optimization checklist.

PRICING MODEL (service this tool fronts)
  - FREE tier (this tool): hardware detection + 3 recommended models + a
    basic checklist. Run it, get a text report.
  - PAID tier (up-sell): a full optimization plan (serving backend choice,
    quantization benchmark, VRAM offload config, and a monitored API proxy).

USAGE
  python llmfit_service.py            # human-readable report to stdout
  python llmfit_service.py --json     # machine-readable report
  python llmfit_service.py --out report.txt

NO third-party packages required. Only the Python standard library.
"""
from __future__ import annotations
import argparse
import json
import platform
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, asdict
from typing import Optional


# ---------------------------------------------------------------------------
# Hardware detection (stdlib only, multi-strategy with graceful fallbacks)
# ---------------------------------------------------------------------------
@dataclass
class Hardware:
    os: str
    python: str
    cpu_name: str = "unknown"
    cpu_model: str = "unknown"
    physical_cores: Optional[int] = None
    logical_cores: Optional[int] = None
    ram_gb: Optional[float] = None
    gpus: list[str] = None
    vram_gb: Optional[float] = None

    def __post_init__(self) -> None:
        if self.gpus is None:
            self.gpus = []


def _ps(text: str, timeout: int = 12) -> Optional[str]:
    if not shutil.which(text):
        return None
    try:
        r = subprocess.run([text], capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else None
    except Exception:
        return None


def _powershell(expr: str, timeout: int = 15) -> Optional[str]:
    if not shutil.which("powershell"):
        return None
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command", expr],
            capture_output=True, text=True, timeout=timeout,
        )
        return r.stdout.strip() or None
    except Exception:
        return None


def _parse_float(s: str) -> Optional[float]:
    m = re.search(r"[-+]?\d*\.?\d+", s or "")
    return float(m.group(0)) if m else None


def detect_hardware() -> Hardware:
    hw = Hardware(os=platform.platform(), python=platform.python_version(), gpus=[])
    uname_s = platform.uname()

    # CPU name
    if uname_s.system == "Windows":
        hw.cpu_name = platform.processor() or "Intel/AMD x86_64"
    else:
        model = uname_s.processor or uname_s.machine
        hw.cpu_name = model if model and model != "unknown" else "unknown"

    # Cores (logical) — portable
    try:
        hw.logical_cores = __import__("os").cpu_count()
    except Exception:
        hw.logical_cores = None

    if uname_s.system == "Linux" and _ps("cat /proc/cpuinfo"):
        # physical cores via CPU cores / package on x86
        try:
            info = _ps("grep -c '^processor' /proc/cpuinfo").strip()
            if info.isdigit() and hw.logical_cores is None:
                hw.logical_cores = int(info)
        except Exception:
            pass
        # RAM
        try:
            mem = _ps("awk '/MemTotal/ {print int($2/1024/1024)}' /proc/meminfo").strip()
            if mem.isdigit():
                hw.ram_gb = float(mem)
        except Exception:
            pass

    if uname_s.system == "Windows":
        # PowerShell: cores + RAM
        ps_cores = _powershell(
            "(Get-CimInstance Win32_ComputerSystem).NumberOfLogicalProcessors")
        if ps_cores and ps_cores.strip().isdigit():
            hw.logical_cores = int(ps_cores.strip())
        ps_physical = _powershell(
            "(Get-CimInstance Win32_Processor | Measure-Object -Property NumberOfCores -Sum).Sum")
        if ps_physical and ps_physical.strip().isdigit():
            hw.physical_cores = int(ps_physical.strip())
        ps_ram = _powershell(
            "Get-CimInstance Win32_ComputerSystem | Select-Object -ExpandProperty TotalPhysicalMemory")
        if ps_ram and ps_ram.strip().isdigit():
            hw.ram_gb = round(int(ps_ram.strip()) / (1024 ** 3), 1)
        # wmic fallback for RAM
        if hw.ram_gb is None:
            wmic_ram = _powershell(
                "wmic computersystem get TotalPhysicalMemory /format:list | "
                "Select-String -Pattern 'TotalPhysicalMemory\\s*=\\s*(\\d+)' | "
                "Select-Object -First 1")
            m = re.search(r"(\d{6,})", wmic_ram or "")
            if m:
                hw.ram_gb = round(int(m.group(1)) / (1024 ** 3), 1)
        # GPU
        ps_gpu = _powershell(
            "Get-CimInstance Win32_VideoController | "
            "Select-Object Name,AdapterRAM | "
            "ForEach-Object { \"$_ .Name = $($_.AdapterRAM / 1MB) MB\" }")
        if ps_gpu:
            for line in ps_gpu.splitlines():
                line = line.strip()
                if not line or "MB=" in line and "=" not in line.replace("MB=", ""):
                    pass
                m = re.search(r"^(.*?)=(\d+)\s*MB$", line)
                if m:
                    name = m.group(1).strip()
                    vram_mb = int(m.group(2))
                    hw.gpus.append(f"{name} ({vram_mb // 1024}GB VRAM)" if vram_mb > 1024 else f"{name} ({vram_mb}MB VRAM)")
                    hw.vram_gb = (vram_mb / 1024) + (hw.vram_gb or 0)

    if uname_s.system == "Darwin":
        # Apple Silicon unified memory
        try:
            htm = _powershell  # noop, just to avoid lint
        except Exception:
            pass
        ram_ps = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True)
        if ram_ps.returncode == 0 and ram_ps.stdout.strip().isdigit():
            hw.ram_gb = round(int(ram_ps.stdout.strip()) / (1024 ** 3), 1)

    # CPU model string (x86)
    if uname_s.system == "Linux":
        model_line = _ps("grep -m1 'model name' /proc/cpuinfo")
        if model_line:
            hw.cpu_model = model_line.split(":", 1)[1].strip()
    elif uname_s.system == "Windows":
        hw.cpu_model = hw.cpu_name

    return hw


# ---------------------------------------------------------------------------
# Model library: realistic memory footprints + context windows
# (int4 ≈ 0.5 bytes/param, int8 ≈ 1 byte/param; +20% overhead for activations)
# ---------------------------------------------------------------------------
@dataclass
class Model:
    name: str
    params_b: float
    int4_gb: float
    int8_gb: float
    ctx_tokens: str
    notes: str = ""


MODELS: list[Model] = [
    Model("phi-3-mini",        3.8,  2.4,  4.0, "8K-32K",  "Very light; 8GB is plenty."),
    Model("llama-3.2-3b",      3.0,  2.0,  3.2, "8K-16K",  "Tiny; great on 8GB laptops."),
    Model("llama-3.2-8b",      8.0,  5.0,  9.0, "8K-16K",  "Sweet spot for 16GB."),
    Model("gemma-2-9b",        9.0,  5.5,  9.5, "8K",      "Strong for 16GB."),
    Model("qwen2.5-7b",        7.0,  4.5,  8.0, "8K-32K",  "Good multilingual; 16GB."),
    Model("llama-3.2-11b-vision", 12.0, 7.5, 12.0, "8K",   "Vision; 16GB comfortable."),
    Model("mistral-14b",      14.0, 9.0, 15.0, "8K",       "16-32GB."),
    Model("qwen2.5-14b",      14.0, 9.0, 15.0, "8K-32K",   "16-32GB."),
    Model("gemma-2-27b",      27.0, 17.0, 28.0, "8K",      "32GB+."),
    Model("qwen2.5-32b",      32.0, 20.0, 33.0, "32K",     "32GB+; needs 64GB for long ctx."),
    Model("mixtral-8x7b",     47.0, 30.0, 48.0, "32K",     "MoE; 64GB ideal."),
    Model("deepseek-v2-lite", 64.0, 40.0, 65.0, "64K",     "64GB+."),
    Model("qwen2.5-72b",      72.0, 46.0, 74.0, "32K-128K","64GB+; quantized multi-GPU best."),
    Model("llama-3.1-70b",    70.0, 45.0, 72.0, "128K",    "64GB+ / multi-GPU."),
    Model("llama-3.1-405b",  405.0, 255.0, 420.0, "128K",  "256GB+ or 4x multi-GPU."),
    Model("deepseek-v3",     671.0, 420.0, 670.0, "128K",  "4-GPU node (H100) territory."),
]


def recommend_models(hw: Hardware) -> dict:
    """Return fit buckets: will_run / tight / wont_run + a top-3 pick."""
    ram = hw.ram_gb
    fit = {"will_run": [], "tight": [], "wont_run": [], "top3": [], "notes": []}

    if ram is None:
        fit["notes"].append(
            "Could not detect system RAM. Re-run with more privileges, or "
            "pass --ram <GB> to override. Recommendations below assume 16GB.")
        ram = 16.0

    for m in MODELS:
        # int4 is the realistic target for most users; check against RAM with 30% headroom
        usable = ram * 0.70
        if m.int4_gb <= usable:
            bucket = "will_run" if (m.int8_gb <= usable * 1.4 or m.int4_gb <= usable * 0.8) else "tight"
            fit[bucket].append(m)
        else:
            fit["wont_run"].append(m)

    # Top 3 = largest that still fits with headroom, prioritizing int4 fit
    candidates = sorted(fit["will_run"], key=lambda x: -x.params_b)
    fit["top3"] = candidates[:3]

    # GPU note
    if hw.vram_gb and hw.vram_gb > 0:
        g = hw.vram_gb
        if g >= 24:
            fit["notes"].append(f"GPU with {g:.0f}GB VRAM detected: run int8 on the GPU, offload int4 to CPU.")
        elif g >= 8:
            fit["notes"].append(f"GPU with {g:.0f}GB VRAM: int4 on GPU, rest on CPU (CPU offload).")
        else:
            fit["notes"].append("Small/entry GPU: stick to int4 GGUF, 8-bit only on 6GB+ cards.")
    else:
        fit["notes"].append("No dedicated GPU detected: use CPU-only GGUF (llama.cpp) or cloud free tier.")

    return fit


def build_report(hw: Hardware, fit: dict) -> str:
    lines = []
    lines.append("# LLM Hardware Compatibility Report (free tier)")
    lines.append(f"Generated: {__import__('datetime').datetime.now().strftime('%Y-%m-%d %H:%M')}  ")
    lines.append("")
    lines.append("## Detected hardware")
    lines.append(f"- OS: {hw.os}")
    lines.append(f"- CPU: {hw.cpu_model or hw.cpu_name}  (cores: {hw.physical_cores or '?'} phys / {hw.logical_cores or '?'} logical)")
    lines.append(f"- RAM: {hw.ram_gb if hw.ram_gb else 'unknown'} GB")
    gpu_line = "; ".join(hw.gpus) if hw.gpus else "none detected"
    lines.append(f"- GPU: {gpu_line}")
    lines.append("")

    def fmt(mlist):
        return ", ".join(f"{m.name} (int4≈{m.int4_gb}GB)" for m in mlist) or "(none)"

    lines.append("## Will run comfortably (int4, CPU or GPU)")
    lines.append(fmt(fit["will_run"]))
    lines.append("")
    lines.append("## Tight fit (works, but watch memory)")
    lines.append(fmt(fit["tight"]))
    lines.append("")
    lines.append("## Will not fit this machine")
    lines.append(fmt(fit["wont_run"]))
    lines.append("")
    lines.append("## Top 3 recommendation")
    if fit["top3"]:
        for i, m in enumerate(fit["top3"], 1):
            lines.append(f"{i}. **{m.name}** — int4 ≈ {m.int4_gb}GB, ctx {m.ctx_tokens}. {m.notes}")
    else:
        lines.append("(none fit — consider a cloud free tier instead)")
    lines.append("")
    lines.append("## Free optimization checklist")
    lines.append("- [ ] Install Ollama or llama.cpp (free, CPU-capable)")
    lines.append("- [ ] Pull your #1 model: `ollama pull " + (fit["top3"][0].name.lower().replace("-", "") if fit["top3"] else "llama3") + "`")
    lines.append("- [ ] Benchmark tokens/sec at your target context, record the number")
    lines.append("- [ ] If slow: switch to int4 GGUF, reduce context, or enable CPU offload")
    lines.append("")
    for n in fit["notes"]:
        lines.append(f"> {n}")
    lines.append("")
    lines.append("---")
    lines.append("## Upgrade to the paid tier (full optimization plan)")
    lines.append("This report is the free tier. The paid tier adds, in 1 session:")
    lines.append("  1. Serving-backend choice (Ollama vs vLLM vs llama.cpp) for your exact RAM/VRAM")
    lines.append("  2. A quantization benchmark (tok/s, latency, quality) on YOUR machine")
    lines.append("  3. VRAM/CPU offload config that actually fits your budget")
    lines.append("  4. A local API proxy (`http://127.0.0.1:5300/api/v1/models`) any app can hit")
    lines.append("Ask: **/llmfit-paid**  —  or reply to the channel with your use case.")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    p = argparse.ArgumentParser(description="LLM hardware compatibility analyzer (free tier).")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--out", metavar="FILE", help="write report to FILE")
    p.add_argument("--ram", metavar="GB", type=float, help="override detected RAM in GB")
    args = p.parse_args()

    hw = detect_hardware()
    if args.ram is not None:
        hw.ram_gb = args.ram
    fit = recommend_models(hw)
    report = build_report(hw, fit)

    if args.json:
        payload = {"hardware": asdict(hw),
                   "fit": {k: ([m.name for m in v] if isinstance(v, list) else v)
                            for k, v in fit.items()},
                   "top3": [asdict(m) for m in fit["top3"]]}
        out = json.dumps(payload, ensure_ascii=False, indent=2)
    else:
        out = report

    print(out)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(out + "\n")
        print(f"\n[written] {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
