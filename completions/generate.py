#!/usr/bin/env python3
"""从一份规格生成 fish / bash / zsh 三种补全，保证三端一致。"""

import pathlib

PROFILES = ["game", "ai", "office", "battery", "silent", "present", "dorm", "dorm_game", "unlimited"]
MUX_MODES = ["status", "snapshot", "diff", "direct", "hybrid", "restore"]

SPEC = {
    "jlpower": {
        "desc": "蛟龙16 Pro 场景化功耗控制",
        "opts": [("--json", None, "输出 JSON"), ("-y", "--yes", "跳过交互确认"),
                 ("-h", "--help", "显示帮助")],
        "subs": {
            "status":  {"desc": "显示当前状态", "args": []},
            "list":    {"desc": "列出所有档位", "args": []},
            "auto":    {"desc": "按插拔电自动选档", "args": []},
            "restore": {"desc": "回到出厂安全状态", "args": [],
                        "opts": [("-y", "--yes", "跳过交互确认")]},
            "reload":  {"desc": "重新加载 /etc/jlpower 配置", "args": []},
            "selftest": {"desc": "一键自检所有通道", "args": []},
            "fan": {"desc": "手动风扇与温控曲线",
                    "args": ["curve", "water", "quiet", "balanced", "cool", "normal", "max", "auto", "show"]},
            "kbd": {"desc": "键盘背光控制",
                    "args": ["status", "off", "0", "1", "2", "3", "4", "rgb"]},
            "battery-limit": {"desc": "硬件电池限充",
                              "args": ["status", "off", "0", "60", "80", "90", "100"]},
            "switch": {"desc": "EC 辅助开关",
                       "args": ["status", "fn_lock", "camera_cutoff", "ac_recovery", "on", "off"]},
            "smu": {"desc": "AMD SMU CO / Curve Shaper / PM Table",
                    "args": ["co", "pmt", "cores", "shaper", "min", "low", "med", "high", "max", "clear"]},
            "history": {"desc": "查看功耗/温度历史", "args": [],
                        "opts": [("--hours", None, "只看最近 N 小时"),
                                 ("--tail", None, "打印最后 N 条"),
                                 ("--json", None, "输出 JSON")]},
            "profile": {"desc": "切换到指定档位", "args": PROFILES},
            "mux":     {"desc": "显卡模式（独显直连/混合，需重启）", "args": MUX_MODES,
                        "opts": [("-y", "--yes", "跳过交互确认")]},
            "game":      {"desc": "游戏 / 重载档", "args": []},
            "ai":        {"desc": "AI / 渲染档", "args": []},
            "office":    {"desc": "插电办公档", "args": []},
            "battery":   {"desc": "拔电续航档", "args": []},
            "silent":    {"desc": "夜深静音档", "args": []},
            "present":   {"desc": "会议 / 演示档", "args": []},
            "dorm":      {"desc": "宿舍日常档", "args": []},
            "dorm_game": {"desc": "宿舍游戏档", "args": []},
            "unlimited": {"desc": "极限解锁档", "args": []},
        },
    },
    "jlpower-tune": {
        "desc": "CPU 降压 / 功耗墙调优",
        "opts": [("-h", "--help", "显示帮助")],
        "subs": {
            "status": {"desc": "现状与工具可用性", "args": []},
            "apply":  {"desc": "写入 CO 偏移（负值=降压）", "args": ["-30","-25","-20","-15","-10","-5","0"]},
            "verify": {"desc": "写入并跑一轮完整验证", "args": ["-35","-30","-25","-20","-15","-10"],
                       "opts": [("--idle", None, "空闲观察秒数"), ("--load", None, "满载秒数")]},
            "sweep":  {"desc": "逐档扫描找稳定边界", "args": [],
                       "opts": [("--from", None, "起始偏移"), ("--step", None, "步长"),
                                ("--to", None, "终止偏移"), ("--idle", None, "空闲秒数"),
                                ("--load", None, "满载秒数")]},
            "burn":   {"desc": "只压测不写 CO（BIOS 管 CO 时用）", "args": [],
                       "opts": [("--idle", None, "空闲秒数"), ("--load", None, "满载秒数"),
                                ("--single", None, "单核秒数")]},
            "reset":  {"desc": "CO 归零", "args": []},
            "report": {"desc": "历史结果表", "args": []},
        },
    },
    "jlpower-probe": {
        "desc": "能力探测（只读）",
        "opts": [("--json", None, "输出 JSON"), ("--write-test", None, "写测试：safe|real"),
                 ("-h", "--help", "显示帮助")],
        "subs": {},
        "pos": ["safe", "real"],
    },
    "jlpower-powerstat": {
        "desc": "分源功耗统计",
        "opts": [("-d", "--seconds", "采样时长秒数"), ("-i", "--interval", "采样间隔秒数"),
                 ("--platform", None, "插电估算的平台开销 W"), ("--calibrate", None, "在电池供电下实测并写入平台开销"),
                 ("--json", None, "输出 JSON"),
                 ("--save", None, "存到历史文件"), ("--live", None, "逐行打印"),
                 ("-q", "--quiet", "不显示采样进度"),
                 ("-h", "--help", "显示帮助")],
        "subs": {},
    },
    "jlpower-top": {
        "desc": "各部件功耗实时 TUI",
        "opts": [("-i", "--interval", "刷新间隔秒数"), ("--once", None, "只打印一次"),
                 ("--preview", None, "渲染一帧纯文本预览"),
                 ("--rows", None, "预览行数"), ("--cols", None, "预览列数"),
                 ("-h", "--help", "显示帮助")],
        "subs": {},
    },
    "jlpowerd": {"desc": "功耗守护进程（systemd 调用）", "opts": [("--etc", None, "配置目录")], "subs": {}},
    "jlpower-user": {"desc": "会话总线转发器（自启动）", "opts": [("-h", "--help", "显示帮助")], "subs": {}},
    "jlpower-gui": {"desc": "蛟龙控制面板（PySide6 + PyQtGraph）", "opts": [("-h", "--help", "显示帮助")], "subs": {}},
    "jlpower-vf": {
        "desc": "NVIDIA V/F 曲线工具",
        "opts": [("--etc", None, "配置目录"), ("-h", "--help", "显示帮助")],
        "subs": {
            "dump": {"desc": "只读导出当前 V/F 曲线", "args": [],
                     "opts": [("--json", None, "输出 JSON")]},
            "preview": {"desc": "预览档位分段 V/F 规划结果", "args": PROFILES},
            "apply": {"desc": "应用指定档位 V/F 曲线（需 root）", "args": PROFILES},
            "reset": {"desc": "清零 V/F 曲线偏移（需 root）", "args": []},
        },
    },
    "jlpower-acpi-patch": {
        "desc": "Arch UKI acpi_override SSDT 补丁工具",
        "opts": [("-h", "--help", "显示帮助")],
        "subs": {
            "status": {"desc": "查看当前 acpi_override 与内核加载状态", "args": []},
            "build": {"desc": "反编译、打补丁、输出 diff 并编译校验",
                      "args": ["audio", "d3cold", "all"],
                      "opts": [("--only", None, "只构建指定补丁"), ("--out", None, "输出目录")]},
            "install": {"desc": "构建并安装 .aml 到 acpi_override 并重建 UKI",
                        "args": ["audio", "d3cold", "all"],
                        "opts": [("--only", None, "只安装指定补丁")]},
            "rollback": {"desc": "移除补丁与 hook 并重建 UKI", "args": []},
        },
    },
    "vram-swap": {
        "desc": "按需借用显存作二线 Swap（应急）",
        "opts": [("-h", "--help", "显示帮助")],
        "subs": {
            "on": {
                "desc": "开启显存 Swap（默认 4 GiB）",
                "args": ["2", "4", "6", "8"],
                "opts": [("--force", None, "电池模式下强制开启")],
            },
            "off": {"desc": "关闭并归还显存", "args": []},
            "status": {"desc": "查看状态与剩余显存", "args": []},
        },
    },
}


def gen_fish(name: str, spec: dict) -> str:
    L = [f"# {name} —— {spec['desc']}（jlpower 自动生成）", f"complete -c {name} -f"]
    subs = spec.get("subs") or {}
    for s, info in subs.items():
        L.append(f'complete -c {name} -n "__fish_use_subcommand" -a {s} -d "{info["desc"]}"')
    for s, info in subs.items():
        for a in info.get("args", []):
            L.append(f'complete -c {name} -n "__fish_seen_subcommand_from {s}" -a "{a}"')
        for short, long, desc in info.get("opts", []):
            flag = f"-s {short[1:]} " if short and short.startswith("-") and not short.startswith("--") else ""
            lng = long or (short if short.startswith("--") else None)
            if lng:
                L.append(f'complete -c {name} -n "__fish_seen_subcommand_from {s}" '
                         f'{flag}-l {lng[2:]} -d "{desc}"')
    for short, long, desc in spec.get("opts", []):
        flag = f"-s {short[1:]} " if short and short.startswith("-") and not short.startswith("--") else ""
        lng = long or (short if short.startswith("--") else None)
        if lng:
            L.append(f'complete -c {name} {flag}-l {lng[2:]} -d "{desc}"')
    for p in spec.get("pos", []):
        L.append(f'complete -c {name} -a "{p}"')
    return "\n".join(L) + "\n"


def gen_bash(name: str, spec: dict) -> str:
    fn = "_" + name.replace("-", "_")
    subs = list((spec.get("subs") or {}).keys())
    words = " ".join(subs + spec.get("pos", []))
    cases = []
    for s, info in (spec.get("subs") or {}).items():
        sub_opts = [(o[1] or o[0]) if isinstance(o, tuple) else o for o in info.get("opts", [])]
        words_sub = list(info.get("args", [])) + sub_opts
        if words_sub:
            cases.append(f'        {s}) COMPREPLY=($(compgen -W "{" ".join(words_sub)}" -- "$cur")) ;;')
    opts = " ".join((o[1] or o[0]) for o in spec.get("opts", []) if (o[1] or o[0]).startswith("--"))
    return f'''# {name} —— {spec['desc']}（jlpower 自动生成）
{fn}() {{
    local cur prev words cword
    _init_completion || return
    local subs="{words}"
    local opts="{opts}"
    if [[ $cword -le 1 ]]; then
        COMPREPLY=($(compgen -W "$subs $opts" -- "$cur"))
        return
    fi
    case "${{words[1]}}" in
{"".join(c + chr(10) for c in cases)}        *) COMPREPLY=($(compgen -W "$opts" -- "$cur")) ;;
    esac
}}
complete -F {fn} {name}
'''


def gen_zsh(name: str, spec: dict) -> str:
    subs = spec.get("subs") or {}
    parts = ["    '(-h --help)'{-h,--help}'[显示帮助]'"]
    for short, long, desc in spec.get("opts", []):
        lng = long or (short if short.startswith("--") else None)
        if lng and lng != "--help":
            parts.append(f"    '{lng}[{desc}]'")
    arg_cases = []
    for s, info in subs.items():
        sub_opts = [(o[1] or o[0]) if isinstance(o, tuple) else o for o in info.get("opts", [])]
        words_sub = list(info.get("args", [])) + sub_opts
        if words_sub:
            arg_cases.append(f"        {s}) compadd -- {' '.join(words_sub)} ;;")
    args_block = (
        "\n    args)\n        case $words[1] in\n"
        + "\n".join(arg_cases)
        + "\n        esac\n        ;;"
    ) if arg_cases else ""
    arg_flags = "-s -A '-*'" if subs else "-s"
    return f'''#compdef {name}
# {name} —— {spec['desc']}（jlpower 自动生成）

_{name.replace("-", "_")}() {{
    local context state state_descr line
    typeset -A opt_args
    _arguments {arg_flags} \\
{(" \\" + chr(10)).join(parts)} \\
        '1: :->cmd' \\
        '*:: :->args'
    case $state in
    cmd)
        local -a subcmds
        subcmds=(
{subs_block(subs)}
        )
        _describe -t commands "{name}" subcmds
        ;;{args_block}
    esac
}}

_{name.replace("-", "_")} "$@"
'''


def subs_block(subs: dict) -> str:
    out = []
    for s, info in subs.items():
        out.append(f"            '{s}:{info['desc']}'")
    return "\n".join(out)


def main() -> int:
    root = pathlib.Path(__file__).resolve().parent
    fish_dir = root / "fish"
    bash_dir = root / "bash"
    zsh_dir = root / "zsh"
    for d in (fish_dir, bash_dir, zsh_dir):
        d.mkdir(exist_ok=True)
    for name, spec in SPEC.items():
        (fish_dir / f"{name}.fish").write_text(gen_fish(name, spec), encoding="utf-8")
        (bash_dir / name).write_text(gen_bash(name, spec), encoding="utf-8")
        (zsh_dir / f"_{name}").write_text(gen_zsh(name, spec), encoding="utf-8")
    print(f"已生成 {len(SPEC)} 个命令 × 3 种 shell")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
