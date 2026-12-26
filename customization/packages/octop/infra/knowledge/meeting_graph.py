"""Obsidian-style note graphs from explicit links, tags and meeting metadata."""

from __future__ import annotations

import hashlib
import posixpath
import re
from collections.abc import Iterable
from pathlib import PurePosixPath
from typing import Literal
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel

from octop.infra.enterprise_resources.models import digest
from octop.infra.utils.frontmatter import parse_frontmatter


class GraphDocument(BaseModel):
    id: str
    path: str
    text: str


class NoteGraphNode(BaseModel):
    id: str
    kind: Literal["note", "tag", "unresolved"]
    label: str
    document_id: str | None = None
    path: str | None = None


class NoteGraphEdge(BaseModel):
    source: str
    target: str
    kind: Literal["link", "tag", "meeting"]


class NoteGraph(BaseModel):
    kb_id: str
    name: str
    revision: str
    note_count: int
    nodes: list[NoteGraphNode]
    edges: list[NoteGraphEdge]


def _body(text: str) -> str:
    lines = []
    fenced = False
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced:
            lines.append(line)
    return re.sub(r"`[^`\n]*`", "", "\n".join(lines))


def _key(path: str) -> str:
    return re.sub(r"\.(?:md|markdown)$", "", path, flags=re.I).strip().casefold()


def build_note_graph(documents: Iterable[GraphDocument], *, kb_id: str, name: str) -> NoteGraph:
    """Read one note at a time; do not retain full bodies in the graph response.

    A link to a name outside this authorized collection stays unresolved. It
    never causes another file, workspace or external URL to be fetched.
    """
    nodes: dict[str, NoteGraphNode] = {}
    aliases: dict[str, set[str]] = {}
    parsed: dict[str, tuple[str, set[str], set[str], str]] = {}
    revisions = []
    for document in documents:
        meta, text = parse_frontmatter(document.text)
        body = _body(text)
        heading = re.search(r"^#\s+(.+)$", body, re.M)
        stem = PurePosixPath(document.path).stem
        readable = re.sub(r"^([0-9]+)-(.+)-[0-9a-f]{16}$", lambda m: m[2] + " #" + m[1][-6:], stem)
        title = heading[1].strip() if heading else readable
        identifier = "note:" + document.id
        nodes[identifier] = NoteGraphNode(
            id=identifier, kind="note", label=title, document_id=document.id, path=document.path
        )
        for alias in {document.path, stem, title}:
            aliases.setdefault(_key(alias), set()).add(identifier)
        tags = meta.get("tags") or []
        if isinstance(tags, str):
            tags = re.split(r"[,，\s]+", tags)
        if not isinstance(tags, list):
            tags = []
        tag_names = {tag.strip().lstrip("#") for tag in tags if isinstance(tag, str)}
        tag_names.update(re.findall(r"(?<![\w/])#([\w/-]+)", body))
        tag_names = {
            tag
            for tag in tag_names
            if tag and not re.search(r"\s", tag) and any(c.isalpha() for c in tag)
        }
        links = {m.strip() for m in re.findall(r"!?\[\[([^\]\n]+)\]\]", body)}
        links.update(re.findall(r"(?<!!)\[[^\]\n]*\]\(([^\s)]+)(?:\s+[^)]*)?\)", body))
        meeting = str(meta.get("octop_meeting") or "")
        if not meeting.isascii() or not meeting.isdigit():
            meeting = ""
        parsed[identifier] = (document.path, tag_names, links, meeting)
        revisions.append(
            (document.id, document.path, hashlib.sha256(document.text.encode()).hexdigest())
        )

    edges: dict[tuple[str, str, str], NoteGraphEdge] = {}

    def connect(first: str, second: str, kind: Literal["link", "tag", "meeting"]) -> None:
        if first == second:
            return
        first, second = sorted((first, second))
        edges[(first, second, kind)] = NoteGraphEdge(source=first, target=second, kind=kind)

    meetings: dict[str, list[str]] = {}
    for identifier in sorted(parsed):
        path, tags, links, meeting = parsed[identifier]
        if meeting:
            meetings.setdefault(meeting, []).append(identifier)
        for tag in sorted(tags):
            key = "tag:" + digest(tag.casefold())[:20]
            nodes.setdefault(key, NoteGraphNode(id=key, kind="tag", label="#" + tag))
            connect(identifier, key, "tag")
        for raw in sorted(links):
            target = unquote(raw.split("|", 1)[0].split("#", 1)[0]).strip().strip("<>")
            if not target or urlsplit(target).scheme or target.startswith("//"):
                continue
            relative = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
            matches = aliases.get(_key(relative), set()) or aliases.get(_key(target), set())
            if len(matches) == 1:
                destination = next(iter(matches))
            else:
                destination = "unresolved:" + digest(_key(target))[:20]
                nodes.setdefault(
                    destination, NoteGraphNode(id=destination, kind="unresolved", label=target)
                )
            connect(identifier, destination, "link")
    for notes in meetings.values():
        # One group uses a star, rather than quadratic links across revisions.
        for identifier in notes[1:]:
            connect(notes[0], identifier, "meeting")
    return NoteGraph(
        kb_id=kb_id,
        name=name,
        revision=digest([kb_id, name, sorted(revisions)]),
        note_count=len(parsed),
        nodes=[nodes[key] for key in sorted(nodes)],
        edges=[edges[key] for key in sorted(edges)],
    )
