"""What the rules of Windows Firewall say about one port. The texts are as the registry of a real Windows 11 has them, names changed."""

from __future__ import annotations

import ipaddress

import pytest

from qwen_proxy.ports import rules

ME, OTHER = "S-1-5-21-1111111111-2222222222-3333333333-1002", "S-1-5-21-1111111111-2222222222-3333333333-1005"
ADAPTER = "{01234567-1234-5678-90AB-AABBCCDDEEFF}"
PROGRAM = r"C:\Python315\pythonw.exe"
ALLOW = "v2.33|Action=Allow|Active=TRUE|Dir=In|"
BLOCK = "v2.33|Action=Block|Active=TRUE|Dir=In|"
EXACT = ALLOW + f"Protocol=6|Profile=Public|LPort=8090|LA4=10.77.0.2|RA4=10.77.0.0/255.255.255.0|IF={ADAPTER}|App={PROGRAM}|Name=Neura|"
STORE_APP = ALLOW + ("Profile=Domain|Profile=Private|Profile=Public|Name=Game|PFN=Microsoft.Gaming_8wekyb3d8bbwe|LUOwn=" + ME
                     + "|EmbedCtxt=Game|Platform=2:6:2|Platform2=GTEQ|")
SANDBOX = BLOCK + ("RA4=0.0.0.0-126.255.255.255|RA4=128.0.0.0-255.255.255.255|RA6=::|RA6=::2-ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff|"
                   f"Name=sandbox_block_inbound|LUAuth=O:LSD:(A;;CC;;;{OTHER})|")


def target(**changes):
    network = ipaddress.ip_network("10.77.0.0/24")
    return rules.Target(**dict(port=8090, address="10.77.0.2", peers=((int(network[1]), int(network[-2])),), adapter=ADAPTER, program=PROGRAM,
                               sids=frozenset((ME, "S-1-5-32-545"))) | changes)


def decide(*texts, **changes):
    options = {key: changes.pop(key) for key in ("default_open", "first") if key in changes}
    return rules.decide([rules.parse(f"r{i}", text) for i, text in enumerate(texts)], target(**changes), **options)


@pytest.mark.parametrize("text,state", [
    (EXACT, "open"), (ALLOW + f"App={PROGRAM}|Name=P|", "open"), (ALLOW + "Name=Everything|", "open"),
    (ALLOW + r"Protocol=6|App=c:\PYTHON315\Pythonw.exe|Name=P|", "open"), (ALLOW + "Protocol=6|LPort=443|LPort2_10=8000-8100|Name=P|", "open"),
    (ALLOW + "Protocol=6|RA4=10.0.0.0/255.0.0.0|Name=P|", "open"), (ALLOW + "RA4=10.77.0.1-10.77.0.254|Name=P|", "open"),
    (ALLOW + "RA4=10.77.0.0/25|RA4=10.77.0.128-10.77.0.255|Name=Two halves|", "open"),
    (ALLOW + "Protocol=6|LPort=8090|RA4=10.77.0.3|Name=One device|", "some"),
    # Nothing of these is about the port.
    (ALLOW + "Protocol=17|LPort=8090|Name=UDP|", "closed"), (ALLOW + "Protocol=6|LPort=80|Name=Other port|", "closed"),
    (ALLOW + "Protocol=6|LPort=RPC|Name=RPC|", "closed"), (ALLOW + "Protocol=6|LPort=RPC-EPMap|Name=RPC|", "closed"),
    (ALLOW + "Protocol=6|LPort2_10=IPHTTPSIn|Name=IPHTTPS|", "closed"), (ALLOW + "Profile=Private|Name=P|", "closed"),
    (ALLOW + r"App=C:\Windows\example.exe|Name=P|", "closed"), (ALLOW + "App=System|Name=P|", "closed"),
    (ALLOW + "Svc=rpcss|Name=P|", "closed"), (ALLOW + "Svc=*|Name=P|", "closed"), (ALLOW + "RA4=192.168.2.0/24|Name=P|", "closed"),
    (ALLOW + "RA6=fe80::/64|Name=IPv6 only|", "closed"), (ALLOW + "LA4=10.77.0.9|Name=P|", "closed"),
    (ALLOW + "IF={00000000-0000-0000-0000-000000000001}|Name=P|", "closed"), (ALLOW + "RA4=DNS|Name=P|", "closed"),
    (ALLOW + "Protocol=6|RPort=53|Name=P|", "closed"), (ALLOW + "Security2=AuthDynEnc|Name=IPsec|", "closed"),
    (ALLOW.replace("TRUE", "FALSE") + "Name=Off|", "closed"), (ALLOW.replace("Dir=In", "Dir=Out") + "Name=Out|", "closed"),
    (ALLOW + "TTK2_22=WFDPrint|Name=Nearby|", "closed"), (STORE_APP, "closed"),
    (BLOCK + "Name=All|", "closed"), (SANDBOX, "closed"),
    # These depend on what only Windows knows.
    (ALLOW + "RA4=Intranet|Name=P|", "unclear"), (ALLOW + "IFType=Wireless|Name=P|", "unclear"), (ALLOW + "NewToken=1|Name=P|", "unclear"),
    (ALLOW + "Protocol=new|Name=P|", "unclear"), (ALLOW + "Protocol=6|LPort=NewKeyword|Name=P|", "unclear"), (ALLOW + "Profile=Cloud|Name=P|", "unclear"),
    (ALLOW + "LUAuth=O:LSD:(XA;;CC;;;WD;(x))|Name=P|", "unclear"), (ALLOW + "RA4=LocalSubnet|Name=P|", "unclear"),
])
def test_one_rule(text, state):
    assert decide(text).state == state


@pytest.mark.parametrize("text", [STORE_APP, SANDBOX, ALLOW + "RA4=Intranet|Name=P|", ALLOW + "IFType=Wireless|Name=P|",
                                  ALLOW + "NewToken=1|Name=P|", ALLOW + "Protocol=6|LPort=RPC|Name=RPC|"])
def test_no_other_rule_hides_a_clear_permission(text):
    answer = decide(text, EXACT, text)
    assert answer.state == "open" and answer.rule.raw == EXACT


def test_a_block_wins_over_every_permission():
    answer = decide(EXACT, BLOCK + "Protocol=6|LPort2_10=8000-9000|Name=Block|")
    assert answer.state == "closed" and answer.rule.one("Name") == "Block"
    answer = decide(EXACT, BLOCK + "RA4=10.77.0.7|Name=One|")
    assert answer.state == "some"
    unclear = decide(EXACT, BLOCK + "IFType=Wireless|Name=Office|")
    assert (unclear.state, unclear.rule.one("Name"), unclear.why) == ("unclear", "Office", "the kind of network")
    # What surely is not about the port does not make an unclear block of it.
    assert decide(EXACT, BLOCK + r"IFType=Wireless|App=C:\x.exe|Name=Office|").state == "open"


@pytest.mark.parametrize("text", [BLOCK + "Protocol=6|LPort=NewKeyword|Name=B|", BLOCK + "Profile=Cloud|Name=B|", BLOCK + "Protocol=new|Name=B|",
                                  BLOCK.replace("=Block", "=Quarantine") + "Name=B|"])
def test_what_is_not_understood_is_never_allowed(text):
    answer = decide(EXACT, text)
    assert answer.state == "unclear" and answer.rule.raw == text and answer.why
    assert decide(EXACT, text + r"App=C:\other.exe|").state == "open"  # but it is surely about another program


def test_an_owner_counts_when_windows_does_not_tell_who_runs_it():
    mine, theirs = (ALLOW + f"Name=A|LUOwn={owner}|" for owner in (ME, OTHER))
    assert decide(mine).state == "open" and decide(theirs).state == "closed" and decide(mine, sids=None).state == "unclear"
    assert decide(mine, sids=None, services=frozenset(("spooler",))).state == "closed"


def test_names_port():
    rule = rules.parse("x", ALLOW + "Protocol=6|LPort=443|LPort2_10=20-25|")
    assert [port for port in (19, 20, 22, 25, 26, 443) if rules.names_port(rule, port)] == [20, 22, 25, 443]
    assert rules.names_port(rules.parse("x", ALLOW), 1) and not rules.names_port(rules.parse("x", ALLOW + "LPort=RPC|"), 135)


@pytest.mark.parametrize("users,state", [
    (f"(A;;CC;;;{ME})", "closed"), ("(A;;CC;;;BU)", "closed"), ("(A;;CC;;;WD)", "open"), (f"(A;;CC;;;{OTHER})", "open"),
    (f"(D;;CC;;;{ME})(A;;CC;;;BU)", "open"), ("(A;;CC;;;ZZ)", "unclear"), ("garbage", "unclear")])
def test_a_block_for_one_user_counts_only_for_his_programs(users, state):
    assert decide(EXACT, BLOCK + f"Name=B|LUAuth=O:LSD:{users}|").state == state


def test_users_of_a_program_windows_does_not_tell_about():
    block = BLOCK + f"Name=B|LUAuth=O:LSD:(A;;CC;;;{OTHER})|"
    assert decide(ALLOW + "Name=A|", block, sids=None).state == "unclear"
    assert decide(ALLOW + "Name=A|", block, sids=None, services=frozenset(("spooler",))).state == "open"


def test_default_and_which_rule_is_named():
    assert decide(default_open=True) == rules.Answer("open") and decide() == rules.Answer("closed")
    wide = ALLOW + "Name=Wide|"
    assert decide(wide, EXACT, first="r1").rule.id == "r1" and decide(wide, EXACT).rule.id == "r0"
    assert decide(ALLOW + "RA4=10.77.0.3|Name=One|", EXACT).rule.raw == EXACT


def test_local_network_store_python_and_services():
    lan = ALLOW + "RA4=LocalSubnet|RA6=LocalSubnet|Name=Lan|"
    assert decide(lan, subnet="10.77.0.0/24").state == "open" and decide(lan, subnet="10.77.0.2/32").state == "unclear"
    package = ALLOW + "PFN=PythonSoftwareFoundation.Python.3.12_qbz5n2kfra8p0|Name=Store Python|"
    assert decide(package, package="PythonSoftwareFoundation.Python.3.12_qbz5n2kfra8p0").state == "open"
    service = ALLOW + r"Protocol=6|LPort=3389|App=C:\Windows\system32\svchost.exe|Svc=TermService|Name=RDP|"
    host = dict(port=3389, program=r"C:\Windows\System32\svchost.exe", ours=False)
    assert decide(service, services=frozenset(("termservice",)), **host).state == "open"
    assert decide(service, services=frozenset(("other",)), **host).state == "closed"
    assert decide(ALLOW + "Protocol=6|LPort=RPC|Name=RPC|", **host).state == "unclear"
    # The file is not told, but its name is.
    unknown = dict(program=None, name="tool.exe")
    assert decide(ALLOW + r"App=C:\x\tool.exe|Name=T|", **unknown).state == "unclear"
    assert decide(ALLOW + r"App=C:\x\other.exe|Name=T|", **unknown).state == "closed"


def test_ipv6_is_a_question_of_its_own():
    six = dict(address="2001:db8::5", peers=rules.whole(6))
    assert decide(ALLOW + "Name=A|", **six).state == "open" and decide(ALLOW + "RA4=1.2.3.4|Name=A|", **six).state == "closed"
    assert decide(ALLOW + "RA6=LocalSubnet|RA4=LocalSubnet|Name=A|", subnet="2001:db8::/64", **six).state == "some"


def test_same_ignores_only_what_windows_rewrites():
    a = rules.parse("x", "v2.10|Action=Allow|Active=TRUE|Dir=In|RA4=10.0.0.1|RA4=10.0.0.2|Name=A|")
    assert rules.same(a, rules.parse("x", "v2.33|Dir=In|Action=Allow|Active=TRUE|RA4=10.0.0.2|RA4=10.0.0.1|Name=A|"))
    assert not rules.same(a, rules.parse("x", a.raw.replace("TRUE", "FALSE")))
    assert rules.same(a, rules.parse("x", a.raw.replace("TRUE", "FALSE")), but=("Active",))
    assert not rules.same(a, None) and rules.same(None, None)
    assert rules.parse("x", "garbage") is rules.parse("x", "") is rules.parse("x", 5) is None
