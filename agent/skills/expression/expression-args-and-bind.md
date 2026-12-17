---
id: expression-args-and-bind
name: 实参绑定陷阱
tags: [表达式, let, 遮蔽, 实参, AND, if, 语法, debug]
when: "表达式语法对但结果错，或嵌套取不到外层值"
---

## 何时用
- 表达式编译过但算出奇怪结果，怀疑实参形状或作用域遮蔽。
- 嵌套 map/filter 里取外层变量总取错或取空。
- 条件分支偶发 null，污染下游。

## 做法
1. 调用 = 单键对象；多键对象（或 $ 开头键）是记录字面量，不是调用。
2. 数组实参位置（map/filter/any/all/count/sum/reduce/take_while 第二参、
   def 的 code 形参）是 AND——每项都要成立；要返回列表用 {"list": [...]}。
3. 嵌套第三层前先 let 绑定成名字；内层 it/idx 会遮蔽外层，不报错只静默算错。
   要同时用外层值，先在外层 let bind 成名字，内层用 var 取。
4. if 永远写全三个参数（条件/成立/否则），写不全返回 null 污染下游。
5. 变量写错（opponent 写成 other）会编译报错并给 suggestion，按它修即可。

## 例子
- 象棋返回 [列,行] 坐标对：map 第二参写 {"list":[{"var":"it"},{"var":"idx"}]}，
  别写 [it, idx]（那会被当 AND）。
- 斗兽棋内层 filter 要按克制环筛外层选中的棋子：外层 let bind 成 p，
  内层 {"var":"p"}，别指望 it 还是外层那个。
- 五子棋连珠计数写 {"if":[cond, val]} 缺否则 → null 传进求和得异常值。

## 反例/坑
- 凭「看起来像数组」就传 [a,b] 当两格列表——实参位置它是 AND，
  只在 list / 字面量位置才是列表。
- 深层嵌套不 let，靠 it/idx 一路传，遮蔽后静默算错且极难查。
- 靠猜变量名和参数顺序——以 list_primitives() 实时输出为准，它给的次序才是真的。
