---
doc_id: PM-001
title: 权限管理规范
category: permission
version: 1.0
---

# 权限管理规范

## 1. 基本原则

### 1.1 最小权限原则
任何账号只应被授予完成当前工作所必需的最小权限集合。可以只读完成的工作不得授予写权限；可以单项目完成的工作不得授予跨项目权限。

### 1.2 授权粒度
权限按「项目 + 用户 + 权限码」三元组授予，不支持平台级全局授权。跨项目需求应分别在每个项目下单独申请。

## 2. 角色与权限边界

### 2.1 角色定义
项目内共有四个角色：owner（负责人）、maintainer（维护者）、developer（开发者）、viewer（只读）。owner 拥有全部权限且不可被他人授予，只能通过项目转交流转。

### 2.2 可授予范围
maintainer 只能授予 developer 与 viewer 级别的权限码；developer 不具备授权能力。任何角色都不得授予高于自身角色的权限，越级授权一律拒绝。

### 2.3 权限码清单
常用权限码包括：resource.request（提交资源申请）、resource.access（访问已分配资源）、resource.view（只读查看资源）、deploy.request（提交部署变更）、deploy.trigger（触发部署）、perm.grant（授权他人）。

## 3. 审批要求

### 3.1 需审批的授权
所有授权操作都必须经过人工审批，审批人须为项目 owner 或 maintainer。审批人不得审批授予自己的权限。

### 3.2 高危权限
deploy.trigger 与 perm.grant 属于高危权限，授予时必须写明使用场景与预期时长，并默认附加到期时间。
