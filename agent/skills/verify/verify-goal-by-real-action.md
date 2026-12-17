---
id: verify-goal-by-real-action
name: 胜负靠实走验证
tags: [验证, 胜负, goal, apply_action, simulate, 终局, 结算]
when: "定义了胜负条件，要确认真能判出来"
---

## 何时用
- 写了 goal.win/lose/draw，想确认它真能达成、winner 正确。
- 担心「表达式看着自洽」但实际走不出终局、或开局即终局。
- 分不清 simulate 和 apply_action 的区别。

## 做法
1. 每条胜负条件都要真走一步验证：eval_rule 传 apply_action=「该赢那手」
   （expr 可省），确认 status.state 变 ended、winner 正确。
2. simulate 只投影不结算——只看表达式值/合法点不算测过，它不会推进终局。
3. 开局必须能正常进行：不得一开局即终局、首手即分胜负。
4. 判胜不靠 when 表达式「看起来自洽」，靠 apply_action 实走出 ended + 正确 winner。
5. 走子入敌子格引擎已自动吃子，胜负判定别重复处理吃子。

## 例子
- 「吃掉对方将即胜」：构造吃掉将那手，apply_action 后确认 ended + 己方 winner。
- 「五连珠获胜」：走成五连那一手实测，别只 eval 一个 count>=5 的表达式。
- 「军棋夺旗」：apply_action 走到敌方大本营那手，确认旗判定触发且 winner 对。

## 反例/坑
- 用 simulate 验证胜负——它不结算，看不出 status 是否真变 ended。
- 只 eval 一个 when 表达式返回 true 就交付，没走完整一手。
- 开局即判终局、首手分胜负——多数是 goal 条件写反或有退化值。
