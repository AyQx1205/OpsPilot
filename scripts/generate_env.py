"""生成带随机强凭证的 .env 文件。

规则：
1. 以 `.env.example` 为模板，只为占位为空的密钥字段生成随机值；
2. 已存在的目标文件绝不覆盖（包括默认的 `.env`）；
3. 不在 stdout/stderr 中回显任何生成的密钥，只输出文件路径与提示；
4. 生成的 43 字符 URL-safe 随机值满足 `app/core/config.py` 的强度基线
   （至少 32 位、至少 8 种不同字符、无空白/控制字符、无弱口令模式），
   可直接通过启动校验，弱值无法通过。

用法：
    python scripts/generate_env.py                 # 生成仓库根目录的 .env
    python scripts/generate_env.py --output path   # 生成到指定新路径（已存在则拒绝）
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TEMPLATE = PROJECT_ROOT / ".env.example"
DEFAULT_OUTPUT = PROJECT_ROOT / ".env"

# 与 Settings 的强校验对应的五类凭证，外加可选 Milvus profile 的 MinIO 凭证
SECRET_KEYS: tuple[str, ...] = (
    "ADMIN_TOKEN",
    "MCP_SERVICE_TOKEN",
    "MCP_USER_TOKEN_SECRET",
    "POSTGRES_PASSWORD",
    "REDIS_PASSWORD",
    "MINIO_ROOT_PASSWORD",
)
MINIO_USER_KEY = "MINIO_ROOT_USER"


def generate_secret(nbytes: int = 32) -> str:
    """生成 URL 安全的高熵凭证（43 个字符，含大小写字母、数字与 -/_）。"""
    return secrets.token_urlsafe(nbytes)


def generated_values() -> dict[str, str]:
    values = {key: generate_secret() for key in SECRET_KEYS}
    values[MINIO_USER_KEY] = "opspilot-minio-" + secrets.token_hex(6)
    return values


def render_env(template: str, values: dict[str, str]) -> str:
    """把模板中对应 KEY= 的行替换为生成值；模板缺少占位项时报错。"""
    rendered: list[str] = []
    replaced: set[str] = set()
    for line in template.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in values:
                rendered.append(f"{key}={values[key]}")
                replaced.add(key)
                continue
        rendered.append(line)
    missing = sorted(set(values) - replaced)
    if missing:
        raise ValueError("模板缺少以下占位项：" + ", ".join(missing))
    return "\n".join(rendered) + "\n"


def generate_env_file(
    output: Path = DEFAULT_OUTPUT, *, template: Path = DEFAULT_TEMPLATE
) -> Path:
    """在新路径生成 .env；目标已存在时拒绝覆盖（不读取、不写回原文件）。"""
    if output.exists():
        raise FileExistsError(f"目标文件已存在，拒绝覆盖：{output}")
    content = render_env(template.read_text(encoding="utf-8"), generated_values())
    output.parent.mkdir(parents=True, exist_ok=True)
    # open(..., "x") 做最后一次原子性防覆盖检查
    with output.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(content)
    if os.name == "posix":
        os.chmod(output, 0o600)
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成带随机强凭证的 .env（不覆盖已有文件）")
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="输出路径（默认仓库根目录 .env；文件已存在时拒绝生成）",
    )
    parser.add_argument(
        "--template",
        type=Path,
        default=DEFAULT_TEMPLATE,
        help="模板路径（默认 .env.example）",
    )
    args = parser.parse_args(argv)
    try:
        path = generate_env_file(args.output, template=args.template)
    except FileExistsError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    print(f"已生成 {path}（未回显任何密钥）。请确认该文件未被提交到版本库。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
