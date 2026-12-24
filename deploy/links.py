"""Generate provider links offline. Never upload templates or embed credentials."""

import argparse
import json
import re
from urllib.parse import urlencode


def public_url(value):
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9._/-]+", value):
        raise ValueError(
            "Use a public HTTPS URL without credentials, query parameters or fragments."
        )
    return value


def deployment_links(
    *, repository, region="cn-hangzhou", ros_template=None, railway_template=None
):
    links = {
        "render": "https://render.com/deploy?"
        + urlencode({"repo": public_url(repository)})
    }
    if ros_template:
        if not re.fullmatch(r"[a-z]+(?:-[a-z0-9]+)+", region):
            raise ValueError("Use an Alibaba Cloud region ID such as cn-hangzhou.")
        query = urlencode({"templateURL": public_url(ros_template)})
        links["aliyun"] = (
            f"https://ros.console.aliyun.com/{region}/stacks/create?{query}"
        )
    if railway_template:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", railway_template):
            raise ValueError(
                "Provide only the published Railway template slug, not a URL or access key."
            )
        links["railway"] = f"https://railway.com/deploy/{railway_template}"
    return links


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repository", required=True, help="Public Git URL containing render.yaml"
    )
    parser.add_argument("--region", default="cn-hangzhou")
    parser.add_argument(
        "--ros-template",
        help="Public URL of the audited ROS YAML accessible to the console",
    )
    parser.add_argument(
        "--railway-template",
        help="Slug of your Railway template with /data and BOSS_CLIENTS_JSON configured",
    )
    try:
        links = deployment_links(**vars(parser.parse_args()))
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(links, indent=2))


if __name__ == "__main__":
    main()
