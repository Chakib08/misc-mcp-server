"""Shared board-inspection script for Linux-based boards (Raspberry Pi, Jetson, generic).

The script is plain POSIX sh so it runs over SSH and over ``adb shell`` alike,
and every probe tolerates missing tools.
"""

from __future__ import annotations

BOARD_INFO_SCRIPT = r"""
echo "== model"
if [ -r /proc/device-tree/model ]; then tr -d '\0' < /proc/device-tree/model; echo; fi
echo "== os"
if [ -r /etc/os-release ]; then . /etc/os-release; echo "$PRETTY_NAME"; fi
getprop ro.build.description 2>/dev/null
echo "== kernel"
uname -a
echo "== uptime"
uptime
echo "== cpu"
echo "cores: $(nproc 2>/dev/null || grep -c ^processor /proc/cpuinfo)"
grep -m1 -iE '^(model name|hardware|cpu model)' /proc/cpuinfo
for f in /sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq; do
  [ -r "$f" ] && echo "cpu0 freq: $(( $(cat $f) / 1000 )) MHz"
done
echo "== memory"
free -h 2>/dev/null || free 2>/dev/null || head -3 /proc/meminfo
echo "== disk"
df -h 2>/dev/null | grep -vE '^(tmpfs|devtmpfs|overlay|none|udev)' | head -15
echo "== temperatures"
for z in /sys/class/thermal/thermal_zone*; do
  if [ -r "$z/temp" ]; then
    t=$(cat "$z/temp" 2>/dev/null) && [ -n "$t" ] && \
      echo "$(cat "$z/type" 2>/dev/null): $(awk "BEGIN{printf \"%.1f\", $t/1000}") C"
  fi
done
echo "== network"
ip -brief addr 2>/dev/null || ifconfig 2>/dev/null | grep -E 'inet |flags'
echo "== jetson"
if [ -r /etc/nv_tegra_release ]; then
  head -1 /etc/nv_tegra_release
  dpkg-query -W -f='nvidia-jetpack ${Version}\n' nvidia-jetpack 2>/dev/null
  command -v nvpmodel >/dev/null 2>&1 && nvpmodel -q 2>/dev/null | head -2
fi
echo "== raspberry_pi"
if command -v vcgencmd >/dev/null 2>&1; then
  vcgencmd get_throttled 2>/dev/null
  vcgencmd measure_temp 2>/dev/null
  vcgencmd measure_clock arm 2>/dev/null
  vcgencmd get_mem gpu 2>/dev/null
fi
"""


def parse_sections(output: str) -> dict[str, str]:
    """Split script output on ``== name`` markers into a dict of non-empty sections."""
    sections: dict[str, list[str]] = {}
    current = "preamble"
    for line in output.splitlines():
        if line.startswith("== "):
            current = line[3:].strip()
            sections.setdefault(current, [])
        else:
            sections.setdefault(current, []).append(line)
    return {k: "\n".join(v).strip() for k, v in sections.items() if "\n".join(v).strip()}


def detect_board(sections: dict[str, str]) -> str:
    model = sections.get("model", "").lower()
    if "jetson" in sections or "nvidia" in model or "jetson" in model:
        return "nvidia_jetson"
    if "raspberry pi" in model:
        return "raspberry_pi"
    return "generic_linux" if sections else "unknown"
