"""MCP server for the identity system, in one of two modes.

  read   what the agent gets: look people up, list systems and roles, see who holds what. Nothing can change.
  admin  what the workflow gets: everything in read, plus grant, revoke and expire. The agent never sees it.

Run:  python -m access_agent.mcp_server --mode read --db data/identity.db --today 2026-12-15
"""

from __future__ import annotations

import argparse
from datetime import date

from mcp.server.fastmcp import FastMCP

from .identity import GrantRefused, Identity


def build(identity: Identity, mode: str) -> FastMCP:
    server = FastMCP(f"identity-{mode}")

    @server.tool()
    def find_people(query: str) -> list[dict]:
        """Find people by part of their name or email. Returns id, name, department, title, manager and status."""
        return identity.find_people(query)

    @server.tool()
    def get_person(person_id: str) -> dict:
        """One person's details by id."""
        return identity.person(person_id) or {"error": f"no person {person_id}"}

    @server.tool()
    def list_systems() -> list[dict]:
        """All business systems, with what each is for."""
        return [{k: s[k] for k in ("id", "name", "description")} for s in identity.systems()]

    @server.tool()
    def list_roles(system_id: str) -> list[dict]:
        """The roles of one system, lowest level first, with what each allows and its risk."""
        return [{k: r[k] for k in ("id", "name", "description", "risk")} for r in identity.roles(system_id)]

    @server.tool()
    def current_access(person_id: str) -> list[dict]:
        """The roles a person holds now, with expiry dates."""
        return identity.access(person_id)

    if mode == "admin":
        @server.tool()
        def person_by_email(email: str) -> dict:
            """The person with this exact email, or an error."""
            return identity.person_by_email(email) or {"error": "not found"}

        @server.tool()
        def policy_context(person_ids: list[str]) -> dict:
            """Everything the access rules need: the people, their access, the role catalogue, owners and conflicts."""
            people = {pid: identity.person(pid) for pid in person_ids if pid}
            return {"people": people, "access": {pid: identity.access(pid) for pid in people if people[pid]},
                    "roles": identity.roles(), "systems": identity.systems(), "conflicts": identity.conflicts(),
                    "security_lead": identity.security_lead()}

        @server.tool()
        def grant_role(person_id: str, role_id: str, expires_on: str, request_ref: str) -> dict:
            """Grant a role until a date. Refused if the person is inactive, already holds it, or holds a conflicting role."""
            try:
                return identity.grant(person_id, role_id, expires_on, request_ref)
            except GrantRefused as e:
                return {"granted": False, "error": str(e)}

        @server.tool()
        def revoke_role(person_id: str, role_id: str, why: str) -> dict:
            """Remove a role from a person."""
            return identity.revoke(person_id, role_id, why)

        @server.tool()
        def revoke_expired(as_of: str) -> list[dict]:
            """Remove every grant whose expiry date is before the given date."""
            return identity.revoke_expired(as_of)

    return server


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["read", "admin"], required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--today")
    args = parser.parse_args()
    today = date.fromisoformat(args.today) if args.today else None
    build(Identity(args.db, today), args.mode).run(transport="stdio")


if __name__ == "__main__":
    main()
