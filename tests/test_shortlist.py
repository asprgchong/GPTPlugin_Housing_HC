"""Saving, listing and removing homes. The last tests go through the real MCP protocol,
the way ChatGPT does, to check that each person gets their own list."""

import pytest
from mcp.shared.memory import create_connected_server_and_client_session as connect

from conftest import ids


def test_save_list_and_remove(plugin):
    assert plugin.save_home("h2")["saved_count"] == 1
    assert plugin.save_home("h5") == {"saved": True, "home_id": "h5", "address": "5 Test St, Apt 2, Chicago, IL 60602",
                                      "saved_count": 2, "kept_for": "nobody"}
    assert set(ids(plugin.list_saved_homes())) == {"h2", "h5"}
    assert plugin.list_saved_homes()["title"] == "2 saved homes"

    assert plugin.remove_saved_home("h2")["removed"] is True
    assert ids(plugin.list_saved_homes()) == ["h5"]
    assert plugin.list_saved_homes()["title"] == "1 saved home"


def test_saving_twice_keeps_one_copy(plugin):
    plugin.save_home("h1")
    assert plugin.save_home("h1")["saved_count"] == 1


def test_a_made_up_home_cannot_be_saved(plugin):
    answer = plugin.save_home("no-such-home")
    assert answer["saved"] is False and "No home has the id" in answer["error"]
    assert plugin.list_saved_homes()["total_matches"] == 0


def test_removing_a_home_that_is_not_saved_changes_nothing(plugin):
    plugin.save_home("h1")
    answer = plugin.remove_saved_home("h2")
    assert answer["removed"] is False and answer["saved_count"] == 1 and "nothing changed" in answer["note"]


def test_search_results_mark_saved_homes(plugin):
    plugin.save_home("h4")
    flags = {home["id"]: home["saved"] for home in plugin.search_homes()["homes"]}
    assert flags["h4"] is True and sum(flags.values()) == 1


def test_saved_homes_carry_the_same_facts_as_search_results(plugin):
    plugin.save_home("h1")
    home = plugin.list_saved_homes()["homes"][0]
    assert home["saved"] is True
    assert home["county"]["garage_spaces"] == 2.0
    assert home["transit"]["train_stations"][0]["name"] == "Alpha"


def test_an_empty_shortlist_says_how_to_fill_it(plugin):
    assert "Nothing is saved yet" in plugin.list_saved_homes()["note"]


# ---------------------------------------------------------------- through the protocol, as ChatGPT calls it

ALICE = {"openai/subject": "alice", "openai/session": "chat-1"}
ALICE_IN_A_NEW_CHAT = {"openai/subject": "alice", "openai/session": "chat-2"}
BOB = {"openai/subject": "bob", "openai/session": "chat-3"}


@pytest.mark.anyio
async def test_each_person_has_their_own_shortlist_and_it_follows_them_between_chats(plugin):
    async with connect(plugin.mcp._mcp_server) as chat:
        async def call(tool, arguments, who):
            return (await chat.call_tool(tool, arguments, meta=who)).structuredContent

        assert (await call("save_home", {"home_id": "h1"}, ALICE))["kept_for"] == "user"
        await call("save_home", {"home_id": "h7"}, ALICE)
        await call("save_home", {"home_id": "h5"}, BOB)

        assert set(ids(await call("list_saved_homes", {}, ALICE_IN_A_NEW_CHAT))) == {"h1", "h7"}
        assert ids(await call("list_saved_homes", {}, BOB)) == ["h5"]

        await call("remove_saved_home", {"home_id": "h1"}, ALICE)
        assert ids(await call("list_saved_homes", {}, ALICE)) == ["h7"]
        assert ids(await call("list_saved_homes", {}, BOB)) == ["h5"]          # Bob's list was not touched


@pytest.mark.anyio
async def test_without_a_user_id_the_shortlist_lasts_for_the_conversation_and_says_so(plugin):
    async with connect(plugin.mcp._mcp_server) as chat:
        this_chat, another_chat = {"openai/session": "chat-9"}, {"openai/session": "chat-10"}
        saved = (await chat.call_tool("save_home", {"home_id": "h1"}, meta=this_chat)).structuredContent
        assert saved["kept_for"] == "conversation"
        mine = (await chat.call_tool("list_saved_homes", {}, meta=this_chat)).structuredContent
        assert ids(mine) == ["h1"] and "this conversation only" in mine["note"]
        other = (await chat.call_tool("list_saved_homes", {}, meta=another_chat)).structuredContent
        assert other["total_matches"] == 0
