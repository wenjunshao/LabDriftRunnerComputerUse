---
name: visual-navigator
description: Locate browser panels and actionable targets visually without depending on the remote VM DOM.
---

# 视觉定位

## 输入

当前浏览器截图、原始尺寸、DPI、缩放、窗口位置及目标说明。

## 工作规则

- 区分左侧远程 VM、右侧文档、浏览器工具栏和其他桌面区域。
- 返回目标的截图坐标、置信度和边界；坐标以截图左上角为原点。
- 发生窗口移动、缩放、失焦、最小化或远程画面变化时，重新截图与定位。
- 目标遮挡、区域歧义、坐标无法验证或 VM 断连时，不给出可执行目标。
- 不使用远程 VM 内 DOM、网页元素选择器或浏览器注入脚本。

## 输出

返回目标和区域、截图坐标、置信度、截图标识及风险；无法定位时返回 `blocked`，说明需要的新截图或人工确认。
