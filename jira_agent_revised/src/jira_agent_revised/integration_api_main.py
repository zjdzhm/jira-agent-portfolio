"""Start the private integration API on localhost by default."""

import os

import uvicorn


def main() -> None:
    uvicorn.run(
        'jira_agent_revised.integration_api:create_app',
        factory=True,
        host=os.environ.get('JIRA_REVISED_API_HOST', '127.0.0.1'),
        port=int(os.environ.get('JIRA_REVISED_API_PORT', '8765')),
        workers=1,
    )


if __name__ == '__main__':
    main()
