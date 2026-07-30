#!/usr/bin/env python3

import json
import os
import re
import ssl
import sys
import subprocess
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
    result = []

    while True:

        data = gitlab_get(
            f"groups/{group_id}/subgroups"
            f"?per_page=100&page={page}"
        )

        if not data:
            break

        result.extend(data)
        page += 1

    return result


def get_group_variable(group_id):

    return gitlab_get(
        f"groups/{group_id}/variables/{GROUP_VARIABLE_NAME}",
        allow_404=True
    )


def folder_name(name):

    name = name.lower()

    return re.sub(
        r"[^a-z0-9._-]+",
        "-",
        name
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

            for subgroup in subgroups:
                queue.append(subgroup)

        else:

            leaf_groups.append(group)

    return leaf_groups


def save_config(group):

    group_id = str(group["id"])
    group_name = group["name"]
    group_path = group["full_path"]

    variable = get_group_variable(group_id)

    if not variable:

        log(
            f"CONFIG_CICD no existe en {group_path}"
        )

        return False

    value = variable.get("value", "")

    try:
        parsed = json.loads(value)

    except Exception:

        log(
            f"CONFIG_CICD inválido en {group_path}"
        )

        return False

    target_dir = os.path.join(
        CONFIG_CICD_DIR,
        folder_name(group_name)
    )

    os.makedirs(
        target_dir,
        exist_ok=True
    )

    target_file = os.path.join(
        target_dir,
        "CONFIG_CICD.json"
    )

    new_content = json.dumps(
        parsed,
        indent=2,
        ensure_ascii=False,
        sort_keys=True
    )

    if os.path.exists(target_file):

        with open(
            target_file,
            "r",
            encoding="utf-8"
        ) as f:

            current = f.read()

        if current.strip() == new_content.strip():

            log(
                f"Sin cambios: {group_name}"
            )

            return False

    with open(
        target_file,
        "w",
        encoding="utf-8"
    ) as f:

        f.write(new_content)

    log(
        f"Actualizado: {target_file}"
    )

    return True


def is_git_repo():

    result = subprocess.run(
        [
            "git",
            "rev-parse",
            "--git-dir"
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE
    )

    return result.returncode == 0


def commit_changes():

    if not os.path.isdir(CONFIG_CICD_DIR):
        return

    if not is_git_repo():

        log(
            "No es repositorio git. Se omite commit."
        )

        return

    subprocess.run(
        [
            "git",
            "config",
            "--local",
            "user.name",
            "GitLab CI Bot"
        ],
        check=True
    )

    subprocess.run(
        [
            "git",
            "config",
            "--local",
            "user.email",
            "gitlab-ci@banorte.com"
        ],
        check=True
    )

    subprocess.run(
        [
            "git",
            "add",
            CONFIG_CICD_DIR
        ],
        check=True
    )

    status = subprocess.run(
        [
            "git",
            "status",
            "--porcelain"
        ],
        stdout=subprocess.PIPE,
        text=True
    )

    if not status.stdout.strip():

        log("Sin cambios para commit")
        return

    subprocess.run(
        [
            "git",
            "commit",
            "-m",
            "Actualiza CONFIG_CICD [skip ci]"
        ],
        check=True
    )

    branch = os.getenv(
        "CI_COMMIT_REF_NAME",
        "main"
    )

    subprocess.run(
        [
            "git",
            "push",
            "origin",
            f"HEAD:{branch}"
        ],
        check=True
    )

    log("Commit realizado")


def main():

    root_group = get_group(
        GROUP_ID_SEARCH
    )

    leaf_groups = find_leaf_groups(
        root_group
    )

    changed = 0

    for group in leaf_groups:

        if save_config(group):
            changed += 1

    log(
        f"Grupos hoja encontrados: {len(leaf_groups)}"
    )

    log(
        f"Archivos modificados: {changed}"
    )

    commit_changes()


if __name__ == "__main__":
    main()