"""Is `ferro._body.ENCODED`, the closed list of types the body reader writes back, the whole list?

Every public name of `pydantic.types` and `pydantic.networks` is classified
here: a sample input, or a reason it is not a type that holds a value. Each
sample is validated, and the held value is validated again:

- `stable`: the held value is valid input and comes back equal;
- `needs writing back`: the held value is refused or comes back changed.

Each sample is then read the way `from_dto` and `patch` read a body, through
`held_values` on a one-field body. A stable value is handed over as the body
holds it; a value that needs writing back is handed over as an input that
validates back to what the body holds, or refused naming a fix. A name Pydantic adds is
in neither table, so the first test fails until someone classifies it. The
public names are the same on the Pydantic floor (2.12.0) and the locked
version, and the test runs on both.
"""

import ipaddress
import uuid
import warnings
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

import pydantic
import pydantic.networks
import pydantic.types
import pytest
from pydantic import TypeAdapter, create_model
from pydantic import types as t

from ferro._body import held_values

NOT_A_VALUE_TYPE = {
    "EncoderProtocol": "the protocol an encoder is written to",
    "Base64Encoder": "an encoder, used through EncodedBytes and EncodedStr",
    "GetPydanticSchema": "a hook holding functions the user writes",
    "Tag": "names a union member for a callable Discriminator",
    "Discriminator": "picks a union member; changes no value",
    "UrlConstraints": "bounds on a URL; changes no value",
    "validate_email": "a function",
    "SocketPath": "not sampled: needs a live Unix socket; a path check, as FilePath",
    "EmailStr": "not sampled: needs email-validator, which Ferro does not install; a str",
    "NameEmail": "not sampled: needs email-validator, which Ferro does not install",
}

HERE = Path(__file__)
SOON = datetime.now(timezone.utc) + timedelta(days=30)
AGO = datetime.now(timezone.utc) - timedelta(days=30)

# name: (the type, an input a client could send)
SAMPLES: dict[str, tuple[Any, Any]] = {
    "Strict": (Annotated[int, t.Strict()], 3),
    "StrictStr": (t.StrictStr, "a"),
    "StrictBool": (t.StrictBool, True),
    "StrictBytes": (t.StrictBytes, b"a"),
    "StrictInt": (t.StrictInt, 3),
    "StrictFloat": (t.StrictFloat, 1.5),
    "conbytes": (t.conbytes(min_length=1), " ab "),
    "conlist": (t.conlist(int, min_length=1), ["1", 2]),
    "conset": (t.conset(int, min_length=1), ["1", 2]),
    "confrozenset": (t.confrozenset(int, min_length=1), ["1", 2]),
    "constr": (t.constr(strip_whitespace=True, to_upper=True), " ab "),
    "StringConstraints": (
        Annotated[str, t.StringConstraints(strip_whitespace=True, to_lower=True)],
        " AB ",
    ),
    "ImportString": (t.ImportString, "math.cos"),
    "conint": (t.conint(gt=0, multiple_of=2), "4"),
    "PositiveInt": (t.PositiveInt, "4"),
    "NegativeInt": (t.NegativeInt, "-4"),
    "NonNegativeInt": (t.NonNegativeInt, "0"),
    "NonPositiveInt": (t.NonPositiveInt, "0"),
    "confloat": (t.confloat(gt=0), "4.5"),
    "PositiveFloat": (t.PositiveFloat, "4.5"),
    "NegativeFloat": (t.NegativeFloat, "-4.5"),
    "NonNegativeFloat": (t.NonNegativeFloat, "0"),
    "NonPositiveFloat": (t.NonPositiveFloat, "0"),
    "FiniteFloat": (t.FiniteFloat, "1.5"),
    "AllowInfNan": (Annotated[float, t.AllowInfNan(True)], "inf"),
    "condecimal": (t.condecimal(max_digits=5, decimal_places=2), "1.10"),
    "UUID1": (t.UUID1, str(uuid.uuid1())),
    "UUID3": (t.UUID3, str(uuid.uuid3(uuid.NAMESPACE_DNS, "a"))),
    "UUID4": (t.UUID4, str(uuid.uuid4())),
    "UUID5": (t.UUID5, str(uuid.uuid5(uuid.NAMESPACE_DNS, "a"))),
    "UUID6": (t.UUID6, "1ef21d2f-1207-6660-8c4f-419efbd44d48"),
    "UUID7": (t.UUID7, "018f2b52-9d7c-7cc0-8c4f-419efbd44d48"),
    "UUID8": (t.UUID8, "018f2b52-9d7c-8cc0-8c4f-419efbd44d48"),
    "FilePath": (t.FilePath, str(HERE)),
    "DirectoryPath": (t.DirectoryPath, str(HERE.parent)),
    "NewPath": (t.NewPath, str(HERE.parent / "no-such-file")),
    "Json": (t.Json[list[int]], "[1, 2]"),
    "Secret": (t.Secret[int], "5"),
    "SecretStr": (t.SecretStr, "s"),
    "SecretBytes": (t.SecretBytes, "s"),
    "PaymentCardNumber": (t.PaymentCardNumber, "4242424242424242"),
    "ByteSize": (t.ByteSize, "1 KB"),
    "PastDate": (t.PastDate, AGO.date().isoformat()),
    "FutureDate": (t.FutureDate, SOON.date().isoformat()),
    "PastDatetime": (t.PastDatetime, AGO.isoformat()),
    "FutureDatetime": (t.FutureDatetime, SOON.isoformat()),
    "condate": (t.condate(gt=date(2000, 1, 1)), "2026-03-01"),
    "AwareDatetime": (t.AwareDatetime, "2026-03-01T15:00:00+02:00"),
    "NaiveDatetime": (t.NaiveDatetime, "2026-03-01T15:00:00"),
    "EncodedBytes": (
        Annotated[bytes, t.EncodedBytes(encoder=t.Base64Encoder)],
        "YUdraA==",
    ),
    "EncodedStr": (Annotated[str, t.EncodedStr(encoder=t.Base64Encoder)], "YUdraA=="),
    "Base64Bytes": (t.Base64Bytes, "YUdraA=="),
    "Base64Str": (t.Base64Str, "YUdraA=="),
    "Base64UrlBytes": (t.Base64UrlBytes, "YUdraA=="),
    "Base64UrlStr": (t.Base64UrlStr, "YUdraA=="),
    "JsonValue": (t.JsonValue, {"a": [1, "b", None]}),
    "OnErrorOmit": (list[t.OnErrorOmit[int]], ["1", "x", 3]),
    "FailFast": (Annotated[list[int], t.FailFast()], ["1", 2]),
    "AnyUrl": (pydantic.AnyUrl, "https://example.com/a?b=1"),
    "AnyHttpUrl": (pydantic.AnyHttpUrl, "https://example.com"),
    "FileUrl": (pydantic.FileUrl, "file:///tmp/a"),
    "FtpUrl": (pydantic.FtpUrl, "ftp://example.com/a"),
    "HttpUrl": (pydantic.HttpUrl, "HTTP://Example.com"),
    "WebsocketUrl": (pydantic.WebsocketUrl, "ws://example.com"),
    "AnyWebsocketUrl": (pydantic.AnyWebsocketUrl, "wss://example.com"),
    "IPvAnyAddress": (pydantic.IPvAnyAddress, "127.0.0.1"),
    "IPvAnyInterface": (pydantic.IPvAnyInterface, "192.168.0.1/24"),
    "IPvAnyNetwork": (pydantic.IPvAnyNetwork, "192.168.0.0/24"),
    "PostgresDsn": (pydantic.PostgresDsn, "postgres://u:p@localhost:5432/db"),
    "CockroachDsn": (pydantic.CockroachDsn, "cockroachdb://u:p@localhost/db"),
    "AmqpDsn": (pydantic.AmqpDsn, "amqp://u:p@localhost"),
    "RedisDsn": (pydantic.RedisDsn, "redis://localhost"),
    "MongoDsn": (pydantic.MongoDsn, "mongodb://localhost/db"),
    "KafkaDsn": (pydantic.KafkaDsn, "kafka://localhost"),
    "NatsDsn": (pydantic.NatsDsn, "nats://localhost"),
    "MySQLDsn": (pydantic.MySQLDsn, "mysql://u:p@localhost/db"),
    "MariaDBDsn": (pydantic.MariaDBDsn, "mariadb://u:p@localhost/db"),
    "ClickHouseDsn": (pydantic.ClickHouseDsn, "clickhouse://localhost/db"),
    "SnowflakeDsn": (pydantic.SnowflakeDsn, "snowflake://u:p@account/db"),
    # Not in pydantic.types, sampled for the same question.
    "(ImportString of a str object)": (t.ImportString, "os.sep"),
    "(bytes)": (bytes, "aGk="),
    "(datetime from a timestamp)": (datetime, 1_700_000_000),
    "(timedelta from seconds)": (timedelta, 90),
    "(Decimal)": (Decimal, "1.10"),
    "(IPv4Address)": (ipaddress.IPv4Address, "127.0.0.1"),
    "(float nan)": (float, "nan"),
}


def same(a: Any, b: Any) -> bool:
    return a is b or a == b or (a != a and b != b)  # a NaN is its own input


def classify(name: str) -> tuple[str, str]:
    """("stable" | "needs writing back", what happened) for one sample."""
    annotation, sent = SAMPLES[name]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        adapter = TypeAdapter(annotation)
        held = adapter.validate_python(sent)
        try:
            again = adapter.validate_python(held)
        except Exception as error:
            said = str(error).splitlines()
            return (
                "needs writing back",
                f"held {held!r} is refused: {said[-2].strip()[:90]}",
            )
    if not same(again, held):
        return "needs writing back", f"held {held!r} reads back as {again!r}"
    return "stable", f"holds {held!r}"


def test_every_public_pydantic_type_is_classified():
    public = set(pydantic.types.__all__) | set(pydantic.networks.__all__)
    classified = set(NOT_A_VALUE_TYPE) | {n for n in SAMPLES if not n.startswith("(")}
    assert public - classified == set(), "Pydantic ships a type this list has not seen"
    assert classified - public == set(), "a classified name is gone from Pydantic"


FOUND_OUTSIDE = {"(ImportString of a str object)"}
"""Samples whose held value is not valid input and which the reader refuses, naming a fix.

`ImportString` holds whatever the path names. When that object is itself a
`str` (`os.sep` is `'/'`), validation imports it again and fails. Nothing
recovers the path from the object, and no column stores one, so it is left
to the guard, which refuses it.
"""


def handed_over(annotation: Any, sent: Any) -> tuple[Any, Any]:
    """(what a one-field body holds, what `held_values` hands over for it)."""
    body_class = create_model("Body", v=(annotation, ...))
    body = body_class.model_validate({"v": sent})
    return body.v, held_values(body, "read()", body_class)["v"]


@pytest.mark.parametrize("name", SAMPLES)
def test_the_reader_hands_over_each_value_as_input_that_reads_back_as_held(name):
    annotation, sent = SAMPLES[name]
    kind, detail = classify(name)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        if name in FOUND_OUTSIDE:
            with pytest.raises(TypeError, match="Make the validator"):
                handed_over(annotation, sent)
            return
        held, handed = handed_over(annotation, sent)
        again = TypeAdapter(annotation).validate_python(handed)

    written_back = handed is not held
    assert written_back == (kind == "needs writing back"), detail
    assert same(again, held), f"handed over {handed!r}, which reads as {again!r}"
