"""Local UTF-8 JSON interface for the ledger."""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import query, tension
from .demo import SCENARIOS, demo
from .model import Rejected
from .service import commands, fields
from .store import connect, dump, init, receipt, submit


def parser():
    root = argparse.ArgumentParser(prog='beltbook', description='离线合成散料实绩簿')
    root.add_argument('--db', required=True, help='SQLite 文件路径')
    subs = root.add_subparsers(dest='domain', required=True)
    subs.add_parser('init', help='初始化模式和空环')
    subs.add_parser('audit', help='核对质量和组分归属')
    show = subs.add_parser('show', help='检索实体及历史证据')
    show.add_argument('kind', choices=['state', 'production', 'recovery', *query.TABLES])
    show.add_argument('id', nargs='?')
    ds = subs.add_parser('demo', help='在空库运行联办演示')
    ds.add_argument('--scenario', choices=SCENARIOS, required=True)
    domains = {key: subs.add_parser(key) for key in ('stockpile', 'transport', 'mechanics', 'handoff')}
    groups = {key: group.add_subparsers(dest='verb', required=True) for key, group in domains.items()}
    for command in commands:
        if ' ' in command:
            domain, verb = command.split()
            leaf = groups[domain].add_parser(verb)
        else:
            leaf = subs.add_parser(command)
        required, optional = fields[command]
        leaf.description = f'通用字段 request_id action_id tick object expected_rev。动作必填 {required or "无"}。可选 retry_of {optional}。'
        leaf.add_argument('--file', type=Path, required=True, help='单个 UTF-8 JSON 事件')
        leaf.set_defaults(command=command)
    groups['mechanics'].add_parser('assess', help='按在带包重算全部运行档位')
    return root


def unique_fields(pairs):
    event = {}
    for key, value in pairs:
        if key in event:
            raise Rejected('DUPLICATE_FIELD', {'field': key})
        event[key] = value
    return event


def invalid_constant(value):
    raise Rejected('INVALID_QUANTITY')


def main(argv=None):
    args = parser().parse_args(argv)
    event = {}
    try:
        if hasattr(args, 'file'):
            event = json.loads(args.file.read_text(encoding='utf-8'), object_pairs_hook=unique_fields,
                               parse_constant=invalid_constant)
        with connect(args.db) as db:
            if args.domain == 'init':
                init(db)
                result = {'result': 'accepted', 'schema_version': 1}
            elif hasattr(args, 'command'):
                result = submit(db, args.command, event)
            elif args.domain == 'demo':
                init(db)
                result = demo(db, args.scenario)
            else:
                db.execute('BEGIN')
                if args.domain == 'show':
                    result = query.show(db, args.kind, args.id)
                elif args.domain == 'audit':
                    result = query.audit(db)
                else:
                    result = tension.assess(db)
                db.commit()
        print(dump(result))
        if isinstance(result, dict):
            return 2 if result.get('result') == 'rejected' or result.get('balanced') is False else 0
        return 0
    except Rejected as exc:
        print(dump(receipt(event if isinstance(event, dict) else {}, exc.code, **exc.details)))
        return 2
    except (ValueError, OSError) as exc:
        print(dump(receipt({}, 'INPUT_ERROR', message=str(exc))))
        return 2
    except sqlite3.Error as exc:
        print(dump(receipt(event if isinstance(event, dict) else {}, 'STORAGE_FAILURE', message=str(exc))))
        return 3


if __name__ == '__main__':
    sys.exit(main())
