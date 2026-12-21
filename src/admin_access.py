"""Owner and delegated Premium checks."""

import logging
import sqlite3

from src import config
from src.database import db_privileges


def is_owner(user_id):
    return type(user_id) is int and user_id == config.get_admin_user_id()


def role(user_id):
    owner = config.get_admin_user_id()
    if owner is None or type(user_id) is not int or not 0 < user_id <= 2**63 - 1:
        return None
    if user_id == owner:
        return 'owner'
    try:
        return 'delegate' if db_privileges.has_access(user_id) else None
    except (sqlite3.Error, OSError):
        logging.getLogger(__name__).warning('Delegated access check unavailable')
        return None
