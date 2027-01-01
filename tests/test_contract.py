"""What the server promises ChatGPT: which tools exist, how they are labelled, and how the panel is served.
These are the things ChatGPT reads before it ever calls a tool, so a mistake here breaks everything quietly."""

import pytest
from mcp.shared.memory import create_connected_server_and_client_session as connect


@pytest.fixture
async def chat(plugin):
    async with connect(plugin.mcp._mcp_server) as session:
        yield session


@pytest.mark.anyio
async def test_the_four_tools(chat):
    tools = {tool.name for tool in (await chat.list_tools()).tools}
    assert tools == {"search_homes", "save_home", "remove_saved_home", "list_saved_homes"}


@pytest.mark.anyio
async def test_tools_are_labelled_honestly(chat):
    """Read-only tools say so. Tools that change something say so, and the one that deletes says that too."""
    labels = {tool.name: tool.annotations for tool in (await chat.list_tools()).tools}
    assert labels["search_homes"].readOnlyHint is True
    assert labels["list_saved_homes"].readOnlyHint is True
    assert labels["save_home"].readOnlyHint is False and labels["save_home"].destructiveHint is False
    assert labels["remove_saved_home"].readOnlyHint is False and labels["remove_saved_home"].destructiveHint is True
    assert all(label.openWorldHint is False for label in labels.values())


@pytest.mark.anyio
async def test_the_internal_context_argument_is_not_offered_to_chatgpt(chat):
    for tool in (await chat.list_tools()).tools:
        assert "ctx" not in tool.inputSchema["properties"], tool.name


@pytest.mark.anyio
async def test_search_inputs_are_typed_so_bad_values_are_rejected(chat, plugin):
    schema = {tool.name: tool for tool in (await chat.list_tools()).tools}["search_homes"].inputSchema["properties"]
    assert "Land" in str(schema["property_types"]) and "price_low" in str(schema["sort"])
    bad = await chat.call_tool("search_homes", {"property_types": "Condo"})       # must be a list
    assert bad.isError
    bad = await chat.call_tool("search_homes", {"sort": "cheapest"})               # not one of the choices
    assert bad.isError


@pytest.mark.anyio
async def test_the_panel_is_served_the_way_chatgpt_expects(chat, plugin):
    listed = (await chat.list_resources()).resources
    assert [str(resource.uri) for resource in listed] == [plugin.PANEL_URI]
    panel = (await chat.read_resource(plugin.PANEL_URI)).contents[0]
    assert panel.mimeType == "text/html;profile=mcp-app"
    assert "<html" in panel.text and "ui/notifications/tool-result" in panel.text
    assert panel.meta["openai/widgetDescription"] == plugin.PANEL_DESCRIPTION
    # The panel may load the map library and map images, and nothing else from outside.
    assert panel.meta["ui"]["csp"] == {"resourceDomains": ["https://unpkg.com", "https://tile.openstreetmap.org"], "connectDomains": []}


@pytest.mark.anyio
async def test_the_tools_that_show_homes_point_at_the_current_panel(chat, plugin):
    tools = {tool.name: tool for tool in (await chat.list_tools()).tools}
    for name in ("search_homes", "list_saved_homes"):
        assert tools[name].meta["ui"]["resourceUri"] == plugin.PANEL_URI
    for name in ("save_home", "remove_saved_home"):
        assert "ui" not in (tools[name].meta or {})


@pytest.mark.anyio
async def test_a_search_through_the_protocol_matches_a_direct_call(chat, plugin):
    through = (await chat.call_tool("search_homes", {"max_price": 250000, "min_garage_spaces": 1})).structuredContent
    direct = plugin.search_homes(max_price=250000, min_garage_spaces=1)
    assert [home["id"] for home in through["homes"]] == [home["id"] for home in direct["homes"]] == ["h1", "h2"]
