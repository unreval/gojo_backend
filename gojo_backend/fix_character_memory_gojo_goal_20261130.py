"""把 gojo 背景记忆里「真正目标」那一句改成事实。

手动执行一次。不要在 gojo_server 启动时调用。
seed_all_characters() 只在 character_memory 为空时预置，所以改 memories.py
不会改已经写入的行。

在 gojo_backend 目录下:
    python fix_character_memory_gojo_goal_20261130.py
    python fix_character_memory_gojo_goal_20261130.py --apply

默认只打印会做什么，不写库。--apply 才在一个事务里写入。
只处理 character_id = 'gojo'，并且只按原内容整句相等来匹配。
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from db import get_conn


CHARACTER_ID = 'gojo'
COLUMNS = 'id, character_id, content, category, keywords, importance, timestamp'

ITEM = {
    'name': 'goal',
    'old': '一直想改变咒术界腐朽的体制，培养强大的下一代是他的真正目标',
    'new': '他在东京都立咒术高专当一年级班主任，带学生上课、出任务。咒术界上层要处死的人，他拦过。',
    'category': '经历',
    'keywords': '咒术界,改革,培养下一代,上层,学生,处死',
    'hint': '真正目标',
}


def _fetch(cur, sql, params):
    cur.execute(sql, params)
    return cur.fetchall()


def _format_row(row):
    return {
        'id': row[0],
        'character_id': row[1],
        'content': row[2],
        'category': row[3],
        'keywords': row[4],
        'importance': row[5],
        'timestamp': None if row[6] is None else str(row[6]),
    }


def _handle(cur, apply, counts):
    item = ITEM
    old_rows = _fetch(
        cur,
        f'SELECT {COLUMNS} FROM character_memory '
        'WHERE character_id = %s AND content = %s',
        (CHARACTER_ID, item['old']),
    )
    if len(old_rows) > 1:
        print(f"[fix-memory] {item['name']} 匹配到 {len(old_rows)} 行，跳过，不动")
        for row in old_rows:
            print(f"[fix-memory]   id={row[0]} content={row[2]}")
        counts['skipped'] += 1
        return
    if len(old_rows) == 1:
        row = old_rows[0]
        print(f"[fix-memory] {item['name']} id={row[0]} 当前：{_format_row(row)}")
        print(f"[fix-memory] {item['name']} 将把内容改为：{item['new']}")
        print(f"[fix-memory] {item['name']} 将把分类改为：{item['category']}")
        print(f"[fix-memory] {item['name']} 将把关键词改为：{item['keywords']}")
        if apply:
            cur.execute(
                'UPDATE character_memory SET content = %s, category = %s, keywords = %s '
                'WHERE id = %s AND character_id = %s AND content = %s '
                'RETURNING id',
                (item['new'], item['category'], item['keywords'],
                 row[0], CHARACTER_ID, item['old']),
            )
            updated = cur.fetchall()
            if len(updated) != 1:
                raise RuntimeError(f"{item['name']} 更新行数不是 1")
            print(f"[fix-memory] {item['name']} 已更新 id={row[0]}")
        counts['updated'] += 1
        return

    new_rows = _fetch(
        cur,
        'SELECT id FROM character_memory WHERE character_id = %s AND content = %s',
        (CHARACTER_ID, item['new']),
    )
    if new_rows:
        ids = ', '.join(str(found[0]) for found in new_rows)
        print(f"[fix-memory] {item['name']} 已应用（id={ids}），跳过")
        counts['skipped'] += 1
        return

    print(f"[fix-memory] {item['name']} 未找到原句，可能在 App 里改过")
    hint_rows = _fetch(
        cur,
        'SELECT id, content FROM character_memory '
        'WHERE character_id = %s AND content LIKE %s',
        (CHARACTER_ID, f"%{item['hint']}%"),
    )
    if hint_rows:
        print(f"[fix-memory] {item['name']} 内容包含「{item['hint']}」的行，供人工判断：")
        for hint_id, hint_content in hint_rows:
            print(f'[fix-memory]   id={hint_id} content={hint_content}')
    else:
        print(f"[fix-memory] {item['name']} 没有内容包含「{item['hint']}」的行")
    counts['skipped'] += 1


def run(apply=False):
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        counts = {'updated': 0, 'deleted': 0, 'skipped': 0}
        _handle(cur, apply, counts)
        if apply:
            conn.commit()
            mode = '已写入'
        else:
            conn.rollback()
            mode = '演练，未写库'
        print(
            f"汇总：改了 {counts['updated']} 条，删了 {counts['deleted']} 条，"
            f"跳过 {counts['skipped']} 条（{mode}）"
        )
        return counts
    except Exception as exc:
        print(f'[fix-memory] 失败，已回滚：{exc}')
        if conn is not None:
            conn.rollback()
        raise
    finally:
        if conn is not None:
            conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='把 gojo「真正目标」那条背景记忆改成事实。默认演练，不写库。')
    parser.add_argument('--apply', action='store_true', help='写库。缺省只打印会做什么。')
    args = parser.parse_args(argv)
    run(apply=args.apply)


if __name__ == '__main__':
    main()
