"""Map results-reader output onto the people in a session.

The colour reader identifies each row by player number (P1-P4, from the
bar colour), which the session's player order defines: the first player
entered is P1, and so on. The cloud readers identify rows by character
name instead, matched through the session's `characters` map. Both maps
are passed in; each row uses whichever its reader filled in.
"""


def ordinal(n):
    """1 -> '1st', 2 -> '2nd', 3 -> '3rd', 11 -> '11th', 12 -> '12th'."""
    n = int(n)
    if 10 <= n % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def map_results(read_result, character_map, number_map, log=print):
    """Build the race payload from a RaceReadResult.

    `character_map` maps a lowercased character name to a person;
    `number_map` maps a player number (1-4) to a person. Returns
    (results_dict, total_times_dict); results_dict matches the shape
    the Flask app expects.
    """
    places = {}
    seen_positions = set()

    for player_result in read_result.players:
        if player_result.player_number:
            person = number_map.get(player_result.player_number)
            if not person:
                log(f"  warning: no player {player_result.player_number} "
                    "in this session, skipping that row")
                continue
        else:
            character = player_result.character.strip()
            person = character_map.get(character.lower())
            if not person:
                log(f"  warning: character '{character}' is not in the "
                    "session's characters map, skipping that row")
                continue

        position = player_result.position
        if position in seen_positions:
            log(f"  warning: finishing position {position} appears twice, "
                "confirm this race carefully")
        seen_positions.add(position)
        places[ordinal(position)] = person

    # dqs / penalties are out of scope for Phase 1 but kept so the payload
    # matches the shape the Flask app and standings logic expect.
    results = {"places": places, "dqs": [], "penalties": {}}
    return results, {}
