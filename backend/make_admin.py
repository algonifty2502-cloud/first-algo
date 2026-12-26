"""python make_admin.py CLIENT_ID : see app/auth/admin_cli.py."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.auth.admin_cli import main  # noqa: E402

if __name__ == "__main__":
    main()
