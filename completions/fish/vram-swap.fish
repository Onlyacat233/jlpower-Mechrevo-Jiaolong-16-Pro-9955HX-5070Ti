# vram-swap —— 按需借用显存作二线 Swap（应急）（jlpower 自动生成）
complete -c vram-swap -f
complete -c vram-swap -n "__fish_use_subcommand" -a on -d "开启显存 Swap（默认 4 GiB）"
complete -c vram-swap -n "__fish_use_subcommand" -a off -d "关闭并归还显存"
complete -c vram-swap -n "__fish_use_subcommand" -a status -d "查看状态与剩余显存"
complete -c vram-swap -n "__fish_seen_subcommand_from on" -a "2"
complete -c vram-swap -n "__fish_seen_subcommand_from on" -a "4"
complete -c vram-swap -n "__fish_seen_subcommand_from on" -a "6"
complete -c vram-swap -n "__fish_seen_subcommand_from on" -a "8"
complete -c vram-swap -n "__fish_seen_subcommand_from on" -l force -d "电池模式下强制开启"
complete -c vram-swap -s h -l help -d "显示帮助"
