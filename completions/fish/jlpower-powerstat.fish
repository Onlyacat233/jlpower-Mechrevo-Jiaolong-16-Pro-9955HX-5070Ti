# jlpower-powerstat —— 分源功耗统计（jlpower 自动生成）
complete -c jlpower-powerstat -f
complete -c jlpower-powerstat -s d -l seconds -d "采样时长秒数"
complete -c jlpower-powerstat -s i -l interval -d "采样间隔秒数"
complete -c jlpower-powerstat -l platform -d "插电估算的平台开销 W"
complete -c jlpower-powerstat -l calibrate -d "在电池供电下实测并写入平台开销"
complete -c jlpower-powerstat -l json -d "输出 JSON"
complete -c jlpower-powerstat -l save -d "存到历史文件"
complete -c jlpower-powerstat -l live -d "逐行打印"
complete -c jlpower-powerstat -s q -l quiet -d "不显示采样进度"
complete -c jlpower-powerstat -s h -l help -d "显示帮助"
