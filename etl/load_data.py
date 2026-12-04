import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import psycopg


def parse_year(value) -> int | None:
    if value is None:
        return None
    if isinstance(value, int):
        return value if 1900 <= value <= 2100 else None
    match = re.search(r"\b(19\d{2}|20\d{2})\b", str(value))
    return int(match.group(1)) if match else None


def parse_number(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = str(value).replace(" ", "").replace(",", ".")
    match = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    return float(match.group(0)) if match else None


def split_cities(cities_raw) -> list[str]:
    if not cities_raw:
        return []
    if isinstance(cities_raw, list):
        parts = cities_raw
    else:
        parts = re.split(r"[,;\n]+", str(cities_raw))
    result = []
    for part in parts:
        name = re.sub(r"^\s*г\.?\s*", "", str(part).strip(), flags=re.IGNORECASE).strip()
        if name and name not in result:
            result.append(name)
    return result


def normalize_methods(methods_raw) -> list[str]:
    if not methods_raw:
        return []
    items = methods_raw if isinstance(methods_raw, list) else [str(methods_raw)]
    result = []
    for item in items:
        for line in str(item).splitlines():
            cleaned = line.strip()
            if cleaned and cleaned not in result:
                result.append(cleaned)
    return result


def get_or_create_platform(cur, name: str = "b17", domain: str = "www.b17.ru") -> int:
    cur.execute(
        """
        INSERT INTO platform (name, domain)
        VALUES (%s, %s)
        ON CONFLICT (domain) DO UPDATE SET name = EXCLUDED.name
        RETURNING platform_id
        """,
        (name, domain),
    )
    return cur.fetchone()[0]


def create_data_export(cur, platform_id: int, json_path: Path) -> int:
    file_bytes = json_path.read_bytes()
    sha256 = hashlib.sha256(file_bytes).hexdigest()
    now = datetime.now(timezone.utc)
    cur.execute(
        """
        INSERT INTO data_export (
            platform_id, collected_at, imported_at,
            source_filename, source_sha256, parser_version
        )
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING export_id
        """,
        (platform_id, now, now, json_path.name, sha256, "v1"),
    )
    return cur.fetchone()[0]


def get_or_create_psychologist(cur, name: str | None) -> int:
    clean_name = (name or "").strip() or None
    if clean_name:
        cur.execute(
            "SELECT psychologist_id FROM psychologist WHERE canonical_name = %s LIMIT 1",
            (clean_name,),
        )
        row = cur.fetchone()
        if row:
            return row[0]

    cur.execute(
        "INSERT INTO psychologist (canonical_name) VALUES (%s) RETURNING psychologist_id",
        (clean_name,),
    )
    return cur.fetchone()[0]


def get_or_create_profile(
    cur, platform_id: int, psychologist_id: int, external_id: str | None, url: str | None
) -> int:
    ext_id = str(external_id).strip() if external_id is not None else None
    if ext_id:
        cur.execute(
            """
            SELECT profile_id FROM profile
            WHERE platform_id = %s AND external_id = %s
            LIMIT 1
            """,
            (platform_id, ext_id),
        )
        row = cur.fetchone()
        if row:
            cur.execute(
                """
                UPDATE profile
                SET psychologist_id = COALESCE(%s, psychologist_id),
                    url = COALESCE(%s, url)
                WHERE profile_id = %s
                """,
                (psychologist_id, url, row[0]),
            )
            return row[0]

    cur.execute(
        """
        INSERT INTO profile (platform_id, psychologist_id, external_id, url)
        VALUES (%s, %s, %s, %s)
        RETURNING profile_id
        """,
        (platform_id, psychologist_id, ext_id, url),
    )
    return cur.fetchone()[0]


def get_or_create_city(cur, city_name: str) -> int:
    cur.execute(
        "SELECT city_id FROM city WHERE name = %s AND region_name IS NULL LIMIT 1",
        (city_name,),
    )
    row = cur.fetchone()
    if row:
        return row[0]
    cur.execute(
        """
        INSERT INTO city (name, region_name, country_code)
        VALUES (%s, NULL, 'RU')
        RETURNING city_id
        """,
        (city_name,),
    )
    return cur.fetchone()[0]


def get_or_create_method(cur, method_name: str) -> int:
    cur.execute(
        """
        INSERT INTO method (name)
        VALUES (%s)
        ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name
        RETURNING method_id
        """,
        (method_name,),
    )
    return cur.fetchone()[0]


def get_or_create_institution(cur, issuer_raw: str | None) -> int | None:
    if not issuer_raw:
        return None
    cleaned = str(issuer_raw).strip()
    if not cleaned:
        return None
    cur.execute(
        "SELECT institution_id FROM institution WHERE canonical_name = %s LIMIT 1",
        (cleaned,),
    )
    row = cur.fetchone()
    if row:
        return row[0]
    cur.execute(
        "INSERT INTO institution (canonical_name) VALUES (%s) RETURNING institution_id",
        (cleaned,),
    )
    return cur.fetchone()[0]


def load_record(cur, record: dict, platform_id: int, export_id: int) -> None:
    now = datetime.now(timezone.utc)
    external_id = record.get("id")
    url = record.get("url")
    name = record.get("name")

    psychologist_id = get_or_create_psychologist(cur, name)
    profile_id = get_or_create_profile(cur, platform_id, psychologist_id, external_id, url)

    cur.execute(
        """
        INSERT INTO profile_snapshot (
            export_id, profile_id, platform_id, observed_at, source_url, raw_payload
        )
        VALUES (%s, %s, %s, %s, %s, %s::jsonb)
        RETURNING snapshot_id
        """,
        (export_id, profile_id, platform_id, now, url, json.dumps(record, ensure_ascii=False)),
    )
    snapshot_id = cur.fetchone()[0]

    # Города
    for city_name in split_cities(record.get("cities")):
        city_id = get_or_create_city(cur, city_name)
        cur.execute(
            """
            INSERT INTO snapshot_city (snapshot_id, city_id, source_label)
            VALUES (%s, %s, %s)
            ON CONFLICT (snapshot_id, city_id) DO NOTHING
            """,
            (snapshot_id, city_id, str(record.get("cities"))),
        )

    # Методы
    for method_name in normalize_methods(record.get("methods")):
        method_id = get_or_create_method(cur, method_name)
        cur.execute(
            """
            INSERT INTO snapshot_method (snapshot_id, method_id)
            VALUES (%s, %s)
            ON CONFLICT (snapshot_id, method_id) DO NOTHING
            """,
            (snapshot_id, method_id),
        )

    # Форматы работы и услуги
    pricing = record.get("pricing") or {}
    for mode in ("offline", "online"):
        mode_block = pricing.get(mode)
        if not isinstance(mode_block, dict):
            continue
        cur.execute(
            """
            INSERT INTO format_offer (
                snapshot_id, mode, available, min_price_reported, max_price_reported, currency_code
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING offer_id
            """,
            (
                snapshot_id,
                mode,
                mode_block.get("available"),
                parse_number(mode_block.get("min_price")),
                parse_number(mode_block.get("max_price")),
                "RUB",
            ),
        )
        offer_id = cur.fetchone()[0]

        services = mode_block.get("services") or []
        for idx, srv in enumerate(services):
            if not isinstance(srv, dict):
                continue
            cur.execute(
                """
                INSERT INTO service (
                    offer_id, source_position, title, price, currency_code, duration_minutes, raw_text
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    offer_id,
                    idx,
                    srv.get("title"),
                    parse_number(srv.get("price")),
                    "RUB",
                    parse_number(srv.get("minutes")),
                    srv.get("raw"),
                ),
            )

    # Разбивка отзывов
    reviews = record.get("reviews") or {}
    breakdown = reviews.get("breakdown") or {}
    if isinstance(breakdown, dict):
        for category_raw, cnt in breakdown.items():
            num = parse_number(cnt)
            if num is not None:
                cur.execute(
                    """
                    INSERT INTO review_breakdown (snapshot_id, category_raw, review_count)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (snapshot_id, category_raw) DO UPDATE
                    SET review_count = EXCLUDED.review_count
                    """,
                    (snapshot_id, str(category_raw), int(num)),
                )

    # Публикации
    content = record.get("content") or {}
    publications = content.get("latest_publications") or []
    for idx, pub in enumerate(publications):
        if not isinstance(pub, dict):
            continue
        cur.execute(
            """
            INSERT INTO publication_observation (
                snapshot_id, source_position, title, source_url, url, kind,
                published_date, published_date_raw, thanks_count, comments_count
            )
            VALUES (%s, %s, %s, %s, %s, %s, NULL, %s, %s, %s)
            """,
            (
                snapshot_id,
                idx,
                pub.get("title"),
                pub.get("source_url") or url,
                pub.get("url"),
                pub.get("kind"),
                pub.get("date") or pub.get("published_date_raw"),
                int(parse_number(pub.get("thanks_count")) or 0),
                int(parse_number(pub.get("comments_count")) or 0),
            ),
        )

    # Образование
    education = record.get("education") or {}
    edu_sources = [
        ("higher_education", education.get("higher_education") or []),
        ("programs", education.get("programs") or []),
        ("courses", education.get("courses") or []),
    ]
    for source_category, items in edu_sources:
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            issuer_raw = item.get("issuer") or item.get("institution")
            institution_id = get_or_create_institution(cur, issuer_raw)
            year_val = parse_year(item.get("year"))
            cur.execute(
                """
                INSERT INTO education_record (
                    snapshot_id, institution_id, source_category, source_position,
                    institution_raw, title, specialty, qualification, field,
                    year_start, year_end, year_single, hours
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    snapshot_id,
                    institution_id,
                    source_category,
                    idx,
                    issuer_raw,
                    item.get("title"),
                    item.get("specialty"),
                    item.get("qualification"),
                    item.get("field"),
                    parse_year(item.get("year_start")),
                    parse_year(item.get("year_end")),
                    year_val,
                    parse_number(item.get("hours")),
                ),
            )


def main() -> None:
    project_root = Path(__file__).resolve().parent.parent
    json_path = Path(os.getenv("JSON_PATH", project_root / "merged_clean.json"))
    conninfo = os.getenv(
        "DATABASE_URL",
        "postgresql://postgres:password123@localhost:5432/psychologists_spb",
    )

    data = json.loads(json_path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        records = data.get("items") or data.get("records") or data.get("data") or []
    else:
        records = data

    with psycopg.connect(conninfo) as conn:
        with conn.cursor() as cur:
            platform_id = get_or_create_platform(cur)
            export_id = create_data_export(cur, platform_id, json_path)

            for idx, record in enumerate(records, start=1):
                if isinstance(record, dict):
                    load_record(cur, record, platform_id, export_id)
                if idx % 200 == 0:
                    print(f"Обработано записей: {idx}/{len(records)}")

        conn.commit()

    print(f"Готово! Загружено записей: {len(records)}")


if __name__ == "__main__":
    main()
