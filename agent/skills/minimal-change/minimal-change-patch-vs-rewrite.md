---
id: minimal-change-patch-vs-rewrite
name: 定点改与整份重写
tags: [最小改动, patch, write_file, 重写, 回滚, 死结, 作用域]
when: "要在定点补丁和整份重写之间选择"
---

## 何时用
- 既有棋种做局部改造，纠结用 patch_rules 还是 write_file 整份重写。
- 同一条错误反复修不好，考虑换写法。
- 改动牵连多分区，担心回滚困难或误伤其他规则。

## 做法
1. 默认定点改：patch_rules(path, value) 改一处；整段 defs 用 patch_rules
   一次替换整个 defs 对象（名字含点号会被路径拆错，别写
   patch_rules("defs.move.ray")）。
2. 只新建棋种才 write_file 整份写 game.json；既有棋种优先增量改，
   别整份重写（腰斩保护会告警）。
3. 只改一条定义/一处原文 → edit_file 精确替换；patch_rules 被拒这个 path 也走
   edit_file，别去改工具代码。
4. 同一错误修 2–3 次仍不通：停止逐条 patch，改用 write_file 整份重写
   （含既有棋种），一次把结构理顺。
5. 作用域按最窄：让我/我方/玩家=单方，双方才双方，对方/AI=对方；
   拿不准按最窄并在 summary 写明。

## 例子
- 象棋只给「炮」加一条走法：patch_rules 改 pieces.pao.moves 一处，
  别重写整个 game.json。
- 军棋重定义多个走法原语：patch_rules("defs", 整个 defs 对象) 一次替换，
  别逐条 patch 到一半自相矛盾。
- 五子棋改了三处仍报「开局无合法动作」：write_file 整份重写，按影响面清单逐项重建。

## 反例/坑
- patch_rules 缺非空 path/value：空参/同参被短路，反复失败会触发重复截停
  （今日三次失败之一：7 次 write_file 缺 path）。
- 既有棋种动不动整份重写：误伤没要求改的规则、可回滚性差、触发腰斩告警。
- 拿不准作用域就写双方，把手感改坏——按最窄，写清楚。
