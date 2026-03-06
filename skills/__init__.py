"""自动扫描 skills/ 下所有 .py，注册继承了 BaseSkill 的类"""
import importlib, pkgutil, inspect
from skills._base import BaseSkill

SKILL_REGISTRY: dict[str, type[BaseSkill]] = {}


def discover_skills() -> dict[str, type[BaseSkill]]:
    """扫描当前包下所有模块，找到 BaseSkill 子类并注册"""
    package = importlib.import_module("skills")
    for _, module_name, _ in pkgutil.iter_modules(package.__path__):
        if module_name.startswith("_"):
            continue
        module = importlib.import_module(f"skills.{module_name}")
        for _, obj in inspect.getmembers(module, inspect.isclass):
            if issubclass(obj, BaseSkill) and obj is not BaseSkill:
                SKILL_REGISTRY[obj.meta.name] = obj
    return SKILL_REGISTRY


# 启动时自动发现
discover_skills()
