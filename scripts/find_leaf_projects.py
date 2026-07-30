#!/usr/bin/env python3

import json
import os
import re
import ssl
import sys
import urllib.parse
import urllib.request
import urllib.error
from collections import deque


ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").rstrip("/")
GROUP_ID_SEARCH = os.getenv("GROUP_ID_SEARCH", "").strip()

GROUP_VARIABLE_NAME = os.getenv(
    "GROUP_VARIABLE_NAME",
    "CONFIG_CICD"
)

CONFIG_CICD_DIR = os.getenv(
    "CONFIG_CICD_DIR",
    "config-cicds"
)


def log(msg):
    print(msg)


def fail(msg):
    print(f"ERROR: {msg}")
    sys.exit(1)


if not ACCESS_TOKEN:
    fail("ACCESS_TOKEN no definido")

if not CI_API_V4_URL:
    fail("CI_API_V4_URL no definido")

if not GROUP_ID_SEARCH:
    fail("GROUP_ID_SEARCH no definido")


def encode_gitlab_id(value):

    value = str(value)

    if value.isdigit():
        return value

    return urllib.parse.quote(value, safe="")


def gitlab_get(path, allow_404=False):

    url = f"{CI_API_V4_URL}/{path}"

    request = urllib.request.Request(
        url,
        headers={
            "PRIVATE-TOKEN": ACCESS_TOKEN
        }
    )

    try:

        with urllib.request.urlopen(
            request,
            context=ssl._create_unverified_context()
        ) as response:

            return json.loads(
                response.read().decode("utf-8")
            )

    except urllib.error.HTTPError as e:

        if allow_404 and e.code == 404:
            return None

        raise


def get_group(group_id):

    return gitlab_get(
        f"groups/{encode_gitlab_id(group_id)}"
    )


def get_subgroups(group_id):

    page = 1

    all_items = []

    while True:

        data = gitlab_get(
            f"groups/{group_id}/subgroups?per_page=100&page={page}"
        )

        if not data:
            break

        all_items.extend(data)

        page += 1

    return all_items


def get_group_variable(group_id):

    return gitlab_get(
        f"groups/{group_id}/variables/{GROUP_VARIABLE_NAME}",
        allow_404=True
    )


def sanitize_folder_name(name):

    return re.sub(
        r"[^a-zA-Z0-9._-]+",
        "-",
        name.strip().lower()
    )


def find_leaf_groups(root_group):

    queue = deque([root_group])

    visited = set()

    leaf_groups = []

    while queue:

        group = queue.popleft()

        group_id = str(group["id"])

        if group_id in visited:
            continue

        visited.add(group_id)

        subgroups = get_subgroups(group_id)

        if subgroups:

            log(
                f"[GRUPO] {group['full_path']} "
                f"-> {len(subgroups)} subgrupos"
            )

            for subgroup in subgroups:
                queue.append(subgroup)

        else:

            leaf_groups.append(group)

            log(
                f"[HOJA] {group['full_path']}"
            )

    return leaf_groups


def save_config(group):

    group_id = str(group["id"])
    group_name = group["name"]
    group_path = group["full_path"]

    variable = get_group_variable(group_id)

    if not variable:

        log(
            f"[SIN CONFIG_CICD] {group_path}"
        )

        return False

    value = variable.get("value")

    if not value:

        log(
            f"[CONFIG_CICD VACIO] {group_path}"
        )

        return False

    try:

        parsed = json.loads(value)

    except Exception:

        log(
            f"[JSON INVALIDO] {group_path}"
        )

        return False

    folder = os.path.join(
        CONFIG_CICD_DIR,
        sanitize_folder_name(group_name)
    )

    os.makedirs(
        folder,
        exist_ok=True
    )

    target_file = os.path.join(
        folder,
        "CONFIG_CICD.json"
    )

    with open(
        target_file,
        "w",
        encoding="utf-8"
    ) as f:

        json.dump(
            parsed,
            f,
            indent=2,
            ensure_ascii=False,
            sort_keys=True
        )

    log(
        f"[EXPORTADO] {target_file}"
    )

    return True


def main():

    print("===================================")
    print("Exportando CONFIG_CICD")
    print("===================================")

    root_group = get_group(
        GROUP_ID_SEARCH
    )

    print(
        f"Grupo raíz: {root_group['full_path']}"
    )

    leaf_groups = find_leaf_groups(
        root_group
    )

    print("")
    print(
        f"Grupos hoja encontrados: {len(leaf_groups)}"
    )

    exported = 0

    for group in leaf_groups:

        if save_config(group):
            exported += 1

    print("")
    print("===================================")
    print("RESUMEN")
    print("===================================")
    print(f"Grupos hoja: {len(leaf_groups)}")
    print(f"CONFIG_CICD exportados: {exported}")
    print(f"Directorio generado: {CONFIG_CICD_DIR}")


if __name__ == "__main__":
    main()