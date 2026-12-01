"""Check, or send, a test push to ONE user's own devices, and print what each device answered.

Dry run by default: FCM validates every saved token and the credentials without delivering anything, so it is safe to
run against any database. `--send` delivers "Prueba de avisos" for real; use it only for your own account (or one whose
owner asked), never to reach other users.

The database and Firebase project are the ones in .env, so the result describes that environment.

  python -m scripts.send_test_push --uid <firebase uid>            # dry run
  python -m scripts.send_test_push --phone +52... --send            # deliver to that user's devices

In Docker: docker exec -i eassymo-20-api-web-1 python -m scripts.send_test_push --uid <uid>
"""

import argparse
import sys

from firebase_admin import auth

from app.repositories import PushSubscriptionRepository as pushSubscriptionRepository
from app.services import push_service
from app.utils.firebase_admin import initialize_firebase

TITLE = "Prueba de avisos"
BODY = "Si ves esto con la app cerrada, tus avisos funcionan."


def _resolve_uid(args: argparse.Namespace) -> str:
    if args.uid:
        return args.uid
    if args.email:
        return auth.get_user_by_email(args.email).uid
    return auth.get_user_by_phone_number(args.phone).uid


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    who = parser.add_mutually_exclusive_group(required=True)
    who.add_argument("--uid")
    who.add_argument("--email")
    who.add_argument("--phone", help="E.164, e.g. +5277...")
    parser.add_argument("--send", action="store_true", help="deliver for real (default: dry run)")
    args = parser.parse_args(argv)

    initialize_firebase()
    uid = _resolve_uid(args)
    subscriptions = pushSubscriptionRepository.find_subscriptions_by_uid(uid)
    print(f"uid {uid}: {len(subscriptions)} device(s) registered")
    for subscription in subscriptions:
        print(f"  - {subscription.get('userAgent') or '?'} (last seen {subscription.get('lastSeenAt')})")

    report = push_service.send_push_report(
        uid,
        title=TITLE,
        body=BODY,
        data={"navigateToUrl": "/notifications", "type": "PUSH_TEST"},
        dry_run=not args.send,
    )
    mode = "SENT" if args.send else "DRY RUN (nothing delivered)"
    print(mode)
    for entry in report:
        line = f"  {entry['device']} …{entry['tokenTail']}: {entry['status']}"
        if entry.get("error"):
            line += f" ({entry['error']})"
        print(line)
    return 0 if report and all(entry["status"] == "sent" for entry in report) else 1


if __name__ == "__main__":
    sys.exit(main())
