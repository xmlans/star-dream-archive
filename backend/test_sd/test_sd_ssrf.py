import pytest

from btrixcloud.sd.ssrf import EndpointPolicy, SafeResolver, UnsafeUrlError, check_url


def fake_resolver(mapping):
    async def resolve(host, port):
        if host not in mapping:
            raise OSError("nxdomain")
        return mapping[host]

    return resolve


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",
        "10.1.2.3",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "255.255.255.255",
        "::1",
        "fe80::1",
        "fd00:ec2::254",
        "::ffff:10.0.0.1",
        "::a00:1",
        "64:ff9b::a00:1",
        "64:ff9b::7f00:1",
        "2002:0a00:0001::1",
        "2002:a9fe:a9fe::1",
        "::ffff:0:7f00:1",
        "::ffff:0:a00:1",
        "fec0::1",
        "198.18.0.1",
        "192.0.0.8",
        "240.0.0.1",
    ],
)
def test_private_addresses_blocked(ip):
    assert not EndpointPolicy().ip_allowed("example.com", ip)


@pytest.mark.parametrize("ip", ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"])
def test_public_addresses_allowed(ip):
    assert EndpointPolicy().ip_allowed("example.com", ip)


@pytest.mark.asyncio
async def test_resolves_and_blocks_private_answers():
    resolver = fake_resolver(
        {"evil.test": ["10.0.0.5"], "good.test": ["93.184.216.34"]}
    )
    await check_url("https://good.test/", EndpointPolicy(), resolver=resolver)
    with pytest.raises(UnsafeUrlError) as info:
        await check_url("https://evil.test/", EndpointPolicy(), resolver=resolver)
    assert info.value.code == "address_not_allowed"


@pytest.mark.asyncio
async def test_any_private_answer_blocks():
    resolver = fake_resolver({"mixed.test": ["93.184.216.34", "127.0.0.1"]})
    with pytest.raises(UnsafeUrlError):
        await check_url("https://mixed.test/", EndpointPolicy(), resolver=resolver)


@pytest.mark.asyncio
async def test_literal_addresses():
    with pytest.raises(UnsafeUrlError):
        await check_url("http://169.254.169.254/latest/", EndpointPolicy())
    with pytest.raises(UnsafeUrlError):
        await check_url("http://[::1]:9000/", EndpointPolicy())
    await check_url("https://93.184.216.34/", EndpointPolicy())


@pytest.mark.asyncio
async def test_allowlist_by_host_and_cidr():
    policy = EndpointPolicy(["Local-Minio", "10.42.0.0/16", " "])
    # allowlisted host needs no DNS lookup
    await check_url("http://local-minio:9000/", policy, resolver=fake_resolver({}))
    await check_url("http://10.42.3.4:9000/", policy)
    with pytest.raises(UnsafeUrlError):
        await check_url("http://10.43.0.1/", policy)


@pytest.mark.asyncio
async def test_scheme_and_https_rules():
    with pytest.raises(UnsafeUrlError) as info:
        await check_url("ftp://example.com/", EndpointPolicy())
    assert info.value.code == "scheme_not_allowed"

    resolver = fake_resolver({"s3.test": ["93.184.216.34"]})
    with pytest.raises(UnsafeUrlError) as info:
        await check_url(
            "http://s3.test/", EndpointPolicy(), require_https=True, resolver=resolver
        )
    assert info.value.code == "https_required"

    await check_url(
        "http://local-minio:9000/", EndpointPolicy(["local-minio"]), require_https=True
    )


@pytest.mark.asyncio
async def test_credentials_and_bad_port_rejected():
    for url in [
        "https://user:pw@example.com/",
        "https://example.com:99999/",
        "https:///x",
    ]:
        with pytest.raises(UnsafeUrlError) as info:
            await check_url(url, EndpointPolicy(), resolver=fake_resolver({}))
        assert info.value.code == "invalid_url"


@pytest.mark.asyncio
async def test_dns_failure():
    with pytest.raises(UnsafeUrlError) as info:
        await check_url(
            "https://nowhere.test/", EndpointPolicy(), resolver=fake_resolver({})
        )
    assert info.value.code == "dns_failed"


class FakeInner:
    def __init__(self, hosts):
        self.hosts = hosts
        self.closed = False

    async def resolve(self, host, port=0, family=0):
        return [
            {
                "hostname": host,
                "host": ip,
                "port": port,
                "family": 2,
                "proto": 0,
                "flags": 0,
            }
            for ip in self.hosts
        ]

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_safe_resolver_drops_private_answers():
    resolver = SafeResolver(
        EndpointPolicy(), inner=FakeInner(["93.184.216.34", "10.0.0.1"])
    )
    answers = await resolver.resolve("x.test", 443)
    assert [a["host"] for a in answers] == ["93.184.216.34"]

    only_private = SafeResolver(EndpointPolicy(), inner=FakeInner(["10.0.0.1"]))
    with pytest.raises(OSError):
        await only_private.resolve("x.test", 443)

    inner = FakeInner([])
    await SafeResolver(EndpointPolicy(), inner=inner).close()
    assert inner.closed
