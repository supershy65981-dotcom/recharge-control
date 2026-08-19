import argparse
import datetime
import secrets
import sqlite3
import string
from pathlib import Path


DB_DEFAULT = "recharge.db"
PREFIX = "ss"
BODY_LENGTH = 19
ALPHABET = string.ascii_uppercase + string.digits


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_schema(conn):
    conn.execute(
        "create table if not exists cdks("
        "code text primary key,"
        "status text default 'unused',"
        "created_at text,"
        "used_at text,"
        "updated_at text)"
    )
    cols = [row[1] for row in conn.execute("pragma table_info(cdks)")]
    if "used_at" not in cols:
        conn.execute("alter table cdks add column used_at text")
    if "updated_at" not in cols:
        conn.execute("alter table cdks add column updated_at text")


def make_code():
    while True:
        body = "".join(secrets.choice(ALPHABET) for _ in range(BODY_LENGTH))
        if any(ch.isalpha() for ch in body) and any(ch.isdigit() for ch in body):
            return PREFIX + body


def parse_count(value):
    try:
        count = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("数量必须是整数")
    if count <= 0:
        raise argparse.ArgumentTypeError("数量必须大于 0")
    if count > 100000:
        raise argparse.ArgumentTypeError("一次最多生成 100000 个，数量太大请分批生成")
    return count


def ask_count():
    while True:
        raw = input("请输入要生成的 CDK 数量：").strip()
        try:
            return parse_count(raw)
        except argparse.ArgumentTypeError as exc:
            print(f"输入错误：{exc}")


def write_output(codes, output_dir):
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    path = output_dir / f"generated_cdks_{stamp}.txt"
    content = "\n".join(codes) + "\n"
    path.write_text(content, encoding="utf-8")
    (output_dir / "latest_generated_cdks.txt").write_text(content, encoding="utf-8")
    return path


def generate_and_insert(db_path, count, output_dir):
    conn = sqlite3.connect(db_path)
    try:
        ensure_schema(conn)
        conn.execute("begin immediate")
        existing = {row[0] for row in conn.execute("select code from cdks")}

        generated = []
        batch_seen = set()
        attempts = 0
        max_attempts = count * 20 + 1000

        while len(generated) < count:
            attempts += 1
            if attempts > max_attempts:
                raise RuntimeError("生成次数过多仍未达到目标数量，请重新运行一次")
            code = make_code()
            if code in existing or code in batch_seen:
                continue
            generated.append(code)
            batch_seen.add(code)

        t = now()
        conn.executemany(
            "insert into cdks(code,status,created_at,updated_at) values(?,?,?,?)",
            [(code, "unused", t, t) for code in generated],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    output_path = write_output(generated, output_dir)
    return generated, output_path


def main():
    parser = argparse.ArgumentParser(description="生成不重复 CDK 并写入 recharge.db")
    parser.add_argument("count", nargs="?", type=parse_count, help="要生成的 CDK 数量")
    parser.add_argument("--db", default=DB_DEFAULT, help="数据库路径，默认 recharge.db")
    parser.add_argument("--output-dir", default=".", help="生成结果 txt 保存目录，默认当前目录")
    args = parser.parse_args()

    count = args.count if args.count is not None else ask_count()
    db_path = Path(args.db)
    output_dir = Path(args.output_dir)

    generated, output_path = generate_and_insert(db_path, count, output_dir)

    print("")
    print(f"生成完成：{len(generated)} 个 CDK")
    print(f"已写入数据库：{db_path.resolve()}")
    print(f"本次生成清单：{output_path.resolve()}")
    print(f"最新清单固定文件：{(output_dir / 'latest_generated_cdks.txt').resolve()}")
    print("")
    print("前 10 个预览：")
    for code in generated[:10]:
        print(code)
    if len(generated) > 10:
        print(f"... 还有 {len(generated) - 10} 个在 txt 文件里")


if __name__ == "__main__":
    main()
