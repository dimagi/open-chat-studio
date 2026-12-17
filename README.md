# Open Chat Studio
[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/dimagi/open-chat-studio) [![codecov](https://codecov.io/github/dimagi/open-chat-studio/graph/badge.svg?token=SUKZMAWM3O)](https://codecov.io/github/dimagi/open-chat-studio)

Open Chat Studio is a platform for building, deploying, and evaluating AI-powered chat applications. It provides tools for working with various LLMs (Large Language Models), creating chatbots, managing conversations, and integrating with different messaging platforms.

[User Documentation](https://docs.openchatstudio.com) | [Developer Documentation](https://developers.openchatstudio.com/)

## Contributing

We welcome contributions to Open Chat Studio! If you're interested in contributing, please check out our [contributing guidelines](https://developers.openchatstudio.com/contributing/) for more information on how to get started.

## Tech Stack
- **Backend:** Python 3.13+, Django, Django REST Framework, Celery
- **Database:** PostgreSQL (with pgvector)
- **Cache/Message Broker:** Redis
- **Frontend:** TypeScript, CSS ([Tailwind](http://tailwindcss.com/) + [DaisyUI](https://daisyui.com/)), HTMX, Alpine.js, webpack, [ReactJS](https://react.dev/) with [React Flow](https://reactflow.dev/) (for specific components)
- **LLM integrations:** OpenAI, Anthropic, Groq, Gemini, Azure, and more
- **Deployment:** Docker, Heroku

## Quick Start Setup

Open Chat Studio uses [UV](https://docs.astral.sh/uv/getting-started/installation/) and [Invoke](https://www.pyinvoke.org/) for dev automation.

### Prerequisites

- Python 3.13 (recommended)
- Node.js >=24.15 <25 or >=26
- Docker and Docker Compose

### Setup

```bash
git clone https://github.com/dimagi/open-chat-studio.git
cd open-chat-studio
uv venv --python 3.13
source .venv/bin/activate
uv sync
inv setup-dev-env   # installs hooks, starts services, migrates DB, builds frontend, creates superuser
./manage.py runserver
```

Run Celery in a separate terminal — required for LLM interactions:

```bash
inv celery
```

For full setup instructions including manual steps, environment configuration, and troubleshooting, see the [Local Development Setup guide](https://developers.openchatstudio.com/getting-started/local-setup/).

## Docker-Only Development Environment

As an alternative to running Django and Celery on the host, you can run the full stack inside Docker — no local Python or Node installation needed.

```bash
cp .env.example .env   # set SECRET_KEY at minimum
docker compose build
docker compose up
```

For the full setup guide, available services, useful commands, and troubleshooting, see the [Docker Development Setup guide](https://developers.openchatstudio.com/getting-started/docker-setup/).

## Deployment

To deploy your own production instance to Heroku:

[![Deploy](https://www.herokucdn.com/deploy/button.svg)](https://www.heroku.com/deploy?template=https://github.com/dimagi/open-chat-studio)

## Getting Help

- **Bug reports & feature requests:** [How to provide feedback](https://developers.openchatstudio.com/contributing/)
- **Developer docs:** [developers.openchatstudio.com](https://developers.openchatstudio.com/)
- **User docs:** [docs.openchatstudio.com](https://docs.openchatstudio.com)

## Contributors

Thanks to everyone who has contributed to Open Chat Studio:

- [@snopoke](https://github.com/snopoke)
- [@SmittieC](https://github.com/SmittieC)
- [@stephherbers](https://github.com/stephherbers)
- [@barry47products](https://github.com/barry47products)
- [@barora05](https://github.com/barora05)
- [@proteusvacuum](https://github.com/proteusvacuum)
- [@preston-56](https://github.com/preston-56)
- [@bahack55](https://github.com/bahack55)
- [@lisa-tarbo](https://github.com/lisa-tarbo)
- [@brian-mecha](https://github.com/brian-mecha)
- [@davidnene](https://github.com/davidnene)
- [@pxwxnvermx](https://github.com/pxwxnvermx)
- [@Davemaina1](https://github.com/Davemaina1)
- [@dtolentino-dimagi](https://github.com/dtolentino-dimagi)
- [@bderenzi](https://github.com/bderenzi)
- [@zandre-eng](https://github.com/zandre-eng)
- [@ndegwaofficial](https://github.com/ndegwaofficial)
- [@ven8462](https://github.com/ven8462)
- [@ezkemboi](https://github.com/ezkemboi)
- [@vaibhavK1199](https://github.com/vaibhavK1199)
- [@cws1121](https://github.com/cws1121)
- [@VicvekSr9485](https://github.com/VicvekSr9485)
- [@Silvokyda](https://github.com/Silvokyda)
- [@uthy4r](https://github.com/uthy4r)
- [@ariefandw](https://github.com/ariefandw)
- [@czue](https://github.com/czue)
- [@lazizbekravshanov](https://github.com/lazizbekravshanov)
- [@yusra-muhtar](https://github.com/yusra-muhtar)
- [@Vincent-Omondi](https://github.com/Vincent-Omondi)
- [@Charl1996](https://github.com/Charl1996)
- [@ctsims](https://github.com/ctsims)
- [@Athooh](https://github.com/Athooh)
- [@Raymond9734](https://github.com/Raymond9734)
- [@jjackson](https://github.com/jjackson)
- [@jerome-white](https://github.com/jerome-white)
- [@pcbeingused33](https://github.com/pcbeingused33)
- [@Stella-Achar-Oiro](https://github.com/Stella-Achar-Oiro)
- [@gpttabrez](https://github.com/gpttabrez)
- [@agbaber](https://github.com/agbaber)
- [@danielpasten](https://github.com/danielpasten)
- [@kaapstorm](https://github.com/kaapstorm)
- [@Ochiengsteven](https://github.com/Ochiengsteven)
- [@nanhe17](https://github.com/nanhe17)

See the full list on [GitHub](https://github.com/dimagi/open-chat-studio/graphs/contributors).
