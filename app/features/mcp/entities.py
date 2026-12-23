"""Tool names Huginn knows to write, shared with config that must not exempt them."""

MEMORY_MUTATIONS = frozenset(
    {
        'write_memory_note',
        'write_memory_notes',
        'edit_memory_note',
        'edit_memory_notes',
        'delete_memory_note',
        'delete_memory_notes',
        'rename_memory_note',
        'rename_memory_notes',
        'evolve_core_persona',
        'update_note_properties',
    },
)


BRIEF_WRITERS = frozenset({'update_agents_file', 'update_brief'})

MUTATING_TOOLS = MEMORY_MUTATIONS | BRIEF_WRITERS
