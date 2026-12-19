from dotenv import load_dotenv

if __package__:
    from .oracle_common import run_oracle
else:
    from oracle_common import run_oracle

load_dotenv()


def _matches(ats: str) -> bool:
    return ("oraclecloud" in ats or "oracle cloud" in ats) and "oracle hcm" not in ats


def run():
    run_oracle(_matches, "Oracle Cloud", allow_ocs_fallback=False)


if __name__ == "__main__":
    run()
