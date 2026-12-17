---
id: topology-board-as-surface
name: 棋盘即写面
tags: [棋盘, 拓扑, 换皮, 区域, 连法, 军棋, topology, board]
when: "需求改变棋盘形态、格子连法或特殊区域"
---

## 何时用
- 玩家要改棋盘形状/大小、加铁路/河界/传送门、划特殊区、加标记或棋子面。
- 换皮类需求（换棋盘形态、换棋子面）容易只换棋子清单就交差，画面与判定脱节。
- 判定几何与视觉表现不一致，提示点和画面说不到一处。

## 做法
1. 先认清：board.topology / visual 与 defs / effects 同为合法写面，不只读。
2. 读现状只用 get_rules_section("board")，照中性骨架填；字段可只写需要的部分，
   写不出来的省略即可。
3. 格子怎么连→ topology.lines / edges（type 取 road/rail/diag/portal）；
   特殊区→ zones（shape 取 rect/polygon/diamond）；标记→ markers。
4. 棋子面、标签、图层、可见性、阶段→ visual.piece_face / label_style /
   layers / visibility / phases。
5. 换形态/换棋子面时，两处都在 board 写面表达，别只动棋子清单。

## 例子
- 「军棋加铁路」：edges 加 type=rail 的连法 + lines 画双线，判定几何和画面同源。
- 「围棋改成不规则棋盘」：grid 改尺寸、zones 定义禁入区，落点判定读同一份 zones。
- 「斗兽棋加兽穴/陷阱」：zones 标特殊格 + effects 写覆盖规则，视觉标记与判定对齐。

## 反例/坑
- 禁止 read_file/grep 去 core/、tools/、static/ 找格式——那是实现，不是样例
  （今日三次失败之一：反复读源码被截停）。样例只认 get_rules_section 现状。
- 只换棋子贴图就当换棋盘：拓扑和视觉写面一个没动，diff 非空却按换皮交付。
- zones 互相重叠会被校验拒绝；坐标 [列,行] 从 0 起、points 至少 2 点、
  grid 尺寸必须和 board.size 一致——这些是硬约束，填前自检。
