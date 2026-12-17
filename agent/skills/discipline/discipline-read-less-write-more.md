---
id: discipline-read-less-write-more
name: 少读多写
tags: [工具纪律, 只读, 源码, 探索, 循环, 卡住, read, loop]
when: "反复读文件/源码，迟迟不动手"
---

## 何时用
- 已经读了三四轮还没写第一笔，或在找一个「标准格式/样例」。
- 想翻平台源码（core/、agent/、tools/、static/）搞清楚字段怎么写。
- 同一个只读工具用相同参数调了好几次。

## 做法
1. 探索有预算：定位用 get_rules_section / list_primitives 各一次就够，
   拿到信息立刻 patch/write 动手。
2. 能力查 list_primitives，现状查 get_rules_section / get_state——
   这就是全部真相来源，别去源码里找。
3. 只读工具同参数只调一次，重调会被短路、有次数上限，到限即拦并可终止任务。
4. 连续多次只读不写是跑偏信号，停下来先写一版。
5. 格式写不出来就省略那个字段，别为了凑格式去翻实现。

## 例子
- 想确认 topology 字段形状：直接 get_rules_section("board") 看现状骨架照抄，
  不要 read_file 去 tools/ 里翻校验代码。
- 想知道某算子参数顺序：list_primitives() 看实时清单，别 grep core/ 源码。
- 军棋加铁路、斗兽棋加兽穴：各读一次 board + 一次 primitives 就动手写 edges/zones，
  而不是连读五个 game.json 找「参考样例」。

## 反例/坑
- 今日三次失败之一：连续只读 52 次被只读循环截停——死盯着源码找答案。
- 反复遍历 games/* 找样例、重复读同一文件——既浪费额度又触发护栏。
- 把「还没完全搞懂格式」当不写的理由——先写一版，编译会告诉你哪里错。
