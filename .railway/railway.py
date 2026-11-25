"""Railway infrastructure for roadie (replaces railway.json).

Preview:  railway config plan     Apply:  railway config apply
Needs the SDK:  pip install -r .railway/requirements.txt
Service variables (ROADIE_PASSWORD, Spotify keys, …) are set in the Railway dashboard,
not here: variables are "unmanaged" so applying this file never touches them.
"""

from railway_sdk import define_railway, project, service, volume

# This repository manages only its own resources in the environment. Other
# repositories export their own partial name.
# See https://docs.railway.com/infrastructure-as-code#multi-repo-projects
PARTIAL = "roadie"


@define_railway
def main(ctx=None):
    # sets, uploads and downloads live here; must survive redeploys
    data = volume("roadie-volume", {"region": "us-west2", "sizeMB": 5000})
    roadie = service(
        "roadie",
        build={"buildEnvironment": "V3", "builder": "DOCKERFILE", "dockerfilePath": "Dockerfile"},
        healthcheck="/health",
        healthcheckTimeout=120,
        # one instance only: jobs run inside the app process, and a volume attaches to one instance
        replicas={"us-west2": 1},
        volumeMounts={"/data": data},
    )
    return project("roadie", variables={"managed": False}, resources=[roadie, data])
