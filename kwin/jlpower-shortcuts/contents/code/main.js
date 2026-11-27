// KWin 6 脚本：注册全局快捷键。
// 注意：KWin 的 callDBus 只能走**会话总线**，而 daemon 在系统总线上，
// 所以这里调的是会话总线上的转发器 jlpower-user（org.jlpower.User）。
function jlp(profile) {
    callDBus("org.jlpower.User", "/org/jlpower/User", "org.jlpower.User",
             "SetProfile", profile, function () {});
}

registerShortcut("jlpower-game",    "jlpower: 游戏 / 重载", "Meta+Shift+F1", function () { jlp("game"); });
registerShortcut("jlpower-ai",      "jlpower: AI / 渲染",   "Meta+Shift+F2", function () { jlp("ai"); });
registerShortcut("jlpower-office",  "jlpower: 插电办公",    "Meta+Shift+F3", function () { jlp("office"); });
registerShortcut("jlpower-present", "jlpower: 会议 / 演示", "Meta+Shift+F4", function () { jlp("present"); });
registerShortcut("jlpower-silent",  "jlpower: 夜深静音",    "Meta+Shift+F5", function () { jlp("silent"); });
registerShortcut("jlpower-battery", "jlpower: 拔电续航",    "Meta+Shift+F6", function () { jlp("battery"); });
registerShortcut("jlpower-auto",    "jlpower: 按电源自动",  "Meta+Shift+F7", function () {
    callDBus("org.jlpower.User", "/org/jlpower/User", "org.jlpower.User", "ApplyAuto", function () {});
});
