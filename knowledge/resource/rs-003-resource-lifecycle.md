---
doc_id: RS-003
title: 资源生命周期与退役
category: resource
version: 1.0
---

# 资源生命周期与退役

## 8. 生命周期状态

### 8.1 状态定义
资源共有四种状态：available（可分配）、allocated（已分配）、maintenance（维护中）、retired（已退役）。只有 available 状态的资源可以被分配给新申请。

### 8.2 状态流转
合法流转路径为：available → allocated → available（退还），或 allocated → maintenance → retired。禁止从 retired 直接回到 available。

## 9. 退役

### 9.1 退役条件
资源连续 90 天处于 maintenance，或硬件规格低于当前标准规格两级以上，可以申请退役。退役须由平台运维确认。

### 9.2 退役影响
退役资源不计入配额用量，也不再出现在可用资源列表中。已退役资源编码不可复用，避免审计溯源时混淆。

## 10. 资源与项目的绑定

### 10.1 绑定规则
一台资源同一时刻只能绑定一个项目。跨项目复用必须先将资源退还至 available，再由目标项目重新申请。
