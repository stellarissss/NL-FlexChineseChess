---
id: recovery-compile-error-by-path
name: 编译报错逐条修
tags: [失败恢复, 编译错误, errors, path, suggestion, 修复]
when: "compile_rules 返回 errors"
---

## 何时用
- compile_rules 失败，返回一串 errors。
- 报错多，不知从哪条开始改。
- 同一条错误改了几轮还在报。

## 做法
1. 逐条读 errors[] 的 path + constraint + suggestion + example，按它定位到具体写点。
2. 一次读完所有错误再改，别报一条改一条来回跑。
3. 未知名字/参数缺或多/结构非法，编译器都会给 suggestion，照它修最省事。
4. 改完回到 compile，直到通过再进 validate/finish。
5. 同一错误连报 ≥3 次 = 死结：停手、回退无效改动，仍不通就如实上报，
   别再逐条 patch（见「定点改与整份重写」）。

## 例子
- 象棋走法报「未知名字 take_whille」：suggestion 给正确拼写，按它改。
- 五子棋连珠报「类型错误：列表不能直接比较」：给列表包 len 再比。
- 军棋改造报多个分区错误：一次性读完，按 path 分组改，compile 一次验证。

## 反例/坑
- 不看 path/suggestion 凭感觉改，越改越偏。
- 同一条错误反复 patch 同一处不动脑——3 次就是死结信号。
- 为让编译过而删掉玩家要的规则，或换成「能编译但不是他要的」——
  做不到就做最接近的可编译实现，差距写进 summary。
