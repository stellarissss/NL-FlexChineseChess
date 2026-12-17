---
id: discipline-compile-as-probe
name: 编译即探针
tags: [工具纪律, 编译, 探针, 心跳, validate, compile, 空转]
when: "拿不准后果，或改了一批还没校验"
---

## 何时用
- 拿不准某改动会不会让开局死棋、有没有合法动作。
- 已经连续编辑若干次，还没 compile 过。
- 想等 validate 才发现问题，结果卡在精细化里空转。

## 做法
1. compile_rules() 是最便宜的探针：拿不准就先编译让它算，别靠脑推、
   也别等到 validate 才暴露。
2. 编辑-校验心跳：每写一批（约几次编辑）就 compile 一次，
   把错误一次性读完再改，别一口气堆几十条微调。
3. 写完第一版立刻 compile：过且 validate ok 就 finish，不要用
   「还能再改好一点」当不校验的理由。
4. validate 降为建议：errors 不再阻止交付，但 compile 硬错仍是硬门禁。
5. 收到连续自测/编译提示就停手推进，别无限精细化。

## 例子
- 象棋「禁止落在九宫某区」后会不会全员钉死：先 compile 看合法动作报错，
  比手推每颗棋子快。
- 军棋新增铁路 def 后拿不准参数名：compile 一次，suggestion 给正确名和 example。
- 五子棋改棋盘尺寸：写完 topology 立刻 compile，别等 AI/胜负全改完才校验。

## 反例/坑
- 今日三次失败之一：56 次工具调用无 compile/validate 被 stale 空转截停——
  盲改不校验。
- 连续多次编辑不 compile，错误层层叠加，最后分不清是哪条引入的。
- 反复重写已编译通过的表达式——「还能更好」不是理由，锁定就推进。
