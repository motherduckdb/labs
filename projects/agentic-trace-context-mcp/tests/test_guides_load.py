import asyncio

import pytest

from src import guides_load as G


def write(d, name, body):
    (d / name).write_text(body)


@pytest.fixture
def guides_dir(tmp_path):
    d = tmp_path / "guides"
    d.mkdir()
    write(d, "README.md", "# not a guide\n")
    write(d, "01-a.md", "---\ntitle: Alpha\ndescription: About alpha.\ntopic: overview\n---\nBody A\n")
    write(d, "02-b.md", "---\ntitle: 'Beta: b'\ndescription: About beta.\ntopic: domains/retail\n---\n# B\n")
    write(d, "03-c.md", "---\ntitle: Gamma\ndescription: About gamma.\ntopic: overview\n---\nC\n")
    return d


def test_load_guides_and_topic_map(guides_dir):
    guides = G.load_guides(guides_dir)
    assert [g.id for g in guides] == ["01-a", "02-b", "03-c"]
    assert guides[1].title == "Beta: b" and guides[1].body == "# B"
    assert G.topic_map(guides, "trace-query") == [
        ("trace-query/overview", ["Alpha", "Gamma"]),
        ("trace-query/domains/retail", ["Beta: b"]),
    ]


@pytest.mark.parametrize("text", [
    "no frontmatter",
    "---\ntitle: x\ndescription: y\n---\nbody",
    "---\ntitle: x\ndescription: y\ntopic: ../up\n---\nbody",
    "---\ntitle: x\ndescription: y\ntopic: ok\n---\n",
])
def test_parse_guide_rejects_bad_files(tmp_path, text):
    p = tmp_path / "bad.md"
    p.write_text(text)
    with pytest.raises(ValueError):
        G.parse_guide(p)


def test_unpublished_and_dry_run(guides_dir, tmp_path):
    lock = tmp_path / "guides.lock.json"
    guides = G.load_guides(guides_dir)
    assert G.unpublished(guides, "trace-query", lock) == ["01-a", "02-b", "03-c"]
    G.write_lock({"01-a": {"uuid": "u1", "topic": "trace-query/overview"},
                  "02-b": {"uuid": "u2", "topic": "trace-query/old"}}, "trace-query", lock)
    assert G.unpublished(guides, "trace-query", lock) == ["02-b", "03-c"]
    assert G.unpublished(guides, "other", lock) == ["01-a", "02-b", "03-c"]
    plan = asyncio.run(G.publish_all(prefix="trace-query", dry_run=True,
                                     guides_dir=guides_dir, lockfile_path=lock))
    assert [(r["id"], r["topic"], r["uuid"], r["action"]) for r in plan] == [
        ("01-a", "trace-query/overview", "u1", "planned"),
        ("02-b", "trace-query/domains/retail", "u2", "planned"),
        ("03-c", "trace-query/overview", None, "planned"),
    ]
    with pytest.raises(RuntimeError, match="generated for prefix"):
        asyncio.run(G.publish_all(prefix="other", dry_run=True,
                                  guides_dir=guides_dir, lockfile_path=lock))


def test_repo_guides_parse():
    # Whatever is in context/guides must parse (README excluded).
    for g in G.load_guides():
        assert g.title and g.description and g.topic and g.body
