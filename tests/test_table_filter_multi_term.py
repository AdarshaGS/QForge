from services.table_filter import NO_MATCH, score_name, score_term, split_terms

TABLES = ["m_client", "m_client_identifier", "f_pii_encryption_master",
          "f_client_master", "loan_account"]


def _visible(text):
    terms = split_terms(text)
    if not terms:
        return TABLES
    return [t for t in TABLES if score_name(t, terms) != NO_MATCH]


def test_split_terms_trims_lowercases_and_drops_empties():
    assert split_terms(" M_Client , ,f_pii,, ") == ["m_client", "f_pii"]
    assert split_terms("") == []
    assert split_terms("   ,  ") == []


def test_single_term_scoring_unchanged():
    assert score_term("m_client", "m_client") == 1000
    assert score_term("m_client_identifier", "m_client") == 900
    assert score_term("f_client_master", "client") == 800
    assert score_term("loan_account", "lnac") == 700
    assert score_term("loan_account", "zzz") == NO_MATCH


def test_multiple_terms_show_union_of_matches():
    assert _visible("m_client, loan") == [
        "m_client", "m_client_identifier", "loan_account"]


def test_best_term_decides_rank():
    # exact for one term beats a mere substring hit from another
    assert score_name("m_client", ["client", "m_client"]) == 1000


def test_trailing_comma_does_not_match_everything():
    assert _visible("loan,") == ["loan_account"]


def test_only_commas_means_no_filter():
    assert _visible(" , ") == TABLES
