将纯前端扩展模块放到本目录的子文件夹中，即可自动被个人工作台识别加载。

目录示例：
  modules/
    demo-pomodoro/
      index.html        <- 入口页面（必需）
      module.json       <- 可选元信息：{"name":"番茄专注钟","subtitle":"25 分钟专注","icon":"pulse"}

详细规范见 `docs/MODULE_SPEC.md`。
