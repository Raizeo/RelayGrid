from app.db.migrate import split_statements


def test_split_statements_ignores_empty_fragments():
    sql = """
    CREATE TABLE example (id integer PRIMARY KEY);
    ;
      
    INSERT INTO example (id) VALUES (1);
    """
    assert split_statements(sql) == [
        "CREATE TABLE example (id integer PRIMARY KEY)",
        "INSERT INTO example (id) VALUES (1)",
    ]


def test_split_statements_preserves_dollar_quoted_blocks():
    sql = """
    -- Leading comment; should not split
    DO $$
    DECLARE
        msg text := 'semi;colon';
    BEGIN
        RAISE NOTICE '%', msg;
    END
    $$;
    ALTER TABLE example ADD COLUMN ok boolean DEFAULT true;
    """
    statements = split_statements(sql)
    assert len(statements) == 2
    assert statements[0].startswith("-- Leading comment; should not split\n    DO $$")
    assert "RAISE NOTICE '%', msg;" in statements[0]
    assert statements[1] == "ALTER TABLE example ADD COLUMN ok boolean DEFAULT true"
