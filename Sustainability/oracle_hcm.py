from dotenv import load_dotenv

if __package__:
    from .oracle_common import run_oracle
else:
    from oracle_common import run_oracle

load_dotenv()


def _matches(ats: str) -> bool:
    return any(tok in ats for tok in ("oracle hcm", "oraclehcm", "oracle_hcm"))


def run():
    run_oracle(_matches, "Oracle HCM", allow_ocs_fallback=True)


if __name__ == "__main__":
    run()
