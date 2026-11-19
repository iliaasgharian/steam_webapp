"""
Manual PICS smoke test — small real-world collection via anonymous Steam PICS.

NOT a full catalog scan. Defaults to a handful of well-known appids so it can be
run safely at any time; override with --appids 730,570,440,400.

Run with (from the backend directory):
    python -m app.scripts.pics_smoke_test
    python -m app.scripts.pics_smoke_test --appids 730,570,440,400

Exit code 0 = anonymous PICS login + product info OK.
Exit code 1 = PICS auth/request failure.
"""

import argparse
import logging

from app.services.pics_client import PicsAuthError, PicsClient, PicsRequestError

DEFAULT_SMOKE_APPIDS = [730, 570, 440, 400, 620]  # CS2, Dota 2, Portal, TF2, Fallout 4


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    parser = argparse.ArgumentParser(description="Anonymous Steam PICS smoke test")
    parser.add_argument(
        "--appids",
        type=str,
        default=",".join(str(a) for a in DEFAULT_SMOKE_APPIDS),
        help="comma-separated appids to probe (default: a small safe set)",
    )
    args = parser.parse_args()

    appids: list[int] = []
    for part in args.appids.split(","):
        part = part.strip()
        if part.isdigit():
            appids.append(int(part))
    appids = appids or list(DEFAULT_SMOKE_APPIDS)

    client = PicsClient()
    try:
        client.connect()
        products = client.get_product_info(appids)
        for appid in sorted(products):
            product = products[appid]
            print(f"appid={appid} name={product.get('name')} type={product.get('type')}")
        print(f"PICS smoke test OK — {len(products)} product(s) resolved for appids {appids}")
        return 0
    except (PicsAuthError, PicsRequestError) as exc:
        print(f"PICS smoke test FAILED: {exc}")
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
