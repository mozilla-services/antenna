# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Cloud function that receives Firefox crash pings and submits them to Antenna.

This is deployed as a gen 2 cloud function with an HTTPS trigger. A Pub/Sub push
subscription on the data platform's crash ping topic POSTs one crash ping per
request to the function.

The source for this function is packaged and uploaded to GCS by CI. See
``crash_ping_submitter/build_zip.sh`` and
``.github/workflows/crash-ping-submitter.yml``. The resources it is deployed
to live in webservices-infra/socorro/tf/modules/crash_ping_submitter.

"""

import base64
import gzip
import logging

import flask
import functions_framework
import msgspec

LOGGER = logging.getLogger(__name__)
logging.basicConfig(
    format="[%(levelname)s] %(message)s", level=logging.INFO, force=True
)


class MalformedMessage(Exception):
    """Raised when a message is malformed and can't be processed correctly."""


class GleanClientInfo(msgspec.Struct, frozen=True):
    client_id: str | None = None


class GleanCrashPing(msgspec.Struct, frozen=True):
    client_info: GleanClientInfo


class MessageAttributes(msgspec.Struct, frozen=True):
    document_id: str | None = None


class PubSubMessage(msgspec.Struct, frozen=True):
    # potentially gzipped, base64-encoded payload (which should be a GleanCrashPing)
    data: str
    attributes: MessageAttributes = MessageAttributes()

    def decode_crash_ping(self) -> GleanCrashPing:
        """Decode the crash ping in the ``data`` field.

        :returns: the GleanCrashPing

        :raises MalformedMessage: if the data can't be base64 decoded, is
        gzipped but truncated, is not JSON or has a non-object payload.

        """
        try:
            # gcloud encodes bytes fields with url-safe base64, while a
            # Pub/Sub POST message encodes bytes fields with standard base64.
            # Using the altchars option allows us to handle both scenarios.
            raw = base64.b64decode(self.data, altchars=b"-_")
        except ValueError as exc:
            raise MalformedMessage(f"Data is not base64: {exc}.") from exc

        # The Glean pipeline compresses payloads, unless it hits a compression
        # error.
        # https://github.com/mozilla/gcp-ingestion/blob/65efa337e606226c01fb2411869c21cb9147bbc1/ingestion-beam/src/main/java/com/mozilla/telemetry/transforms/CompressPayload.java#L64-L71
        #
        # The message.attributes.client_compression in the payload refers
        # to a separate, earlier compression from the client during upload, so
        # we cannot rely on it to check.
        # https://github.com/mozilla/gcp-ingestion/blob/65efa337e606226c01fb2411869c21cb9147bbc1/ingestion-beam/src/main/java/com/mozilla/telemetry/transforms/DecompressPayload.java#L81-L83
        try:
            raw = gzip.decompress(raw)
        except gzip.BadGzipFile as exc:
            LOGGER.warning("Crash ping data was not gzipped: %s.", exc)
        except EOFError as exc:
            raise MalformedMessage(f"Data is gzipped but truncated: {exc}.") from exc

        try:
            return msgspec.json.decode(raw, type=GleanCrashPing)
        except msgspec.DecodeError as exc:
            raise MalformedMessage(f"Failed to decode crash ping data: {exc}.") from exc


class PubSubEnvelope(msgspec.Struct, frozen=True):
    """The payload of a pub/sub push subscription."""

    message: PubSubMessage


@functions_framework.errorhandler(MalformedMessage)
def handle_malformed_message(exc):
    """Turn a message we can't decode into a 400.

    Pub/Sub treats anything other than a 2xx as a negative acknowledgment and
    redelivers the message, which is what we want: the subscription's dead
    letter policy gives up after max_delivery_attempts and forwards the
    message to the dead letter topic, where it can be inspected.

    Without a configured dead-letter policy, Pub/Sub will retry these perma-
    failures indefinitely.

    """
    LOGGER.error("malformed message: %s", exc)
    return flask.jsonify({"msg": str(exc)}), 400


@functions_framework.http
def handle_crash_ping(request: flask.Request):
    """Handle one crash ping delivered by a Pub/Sub push subscription."""
    envelope = request.get_json(silent=True)

    try:
        envelope = msgspec.convert(envelope, PubSubEnvelope)
    except msgspec.DecodeError as exc:
        raise MalformedMessage(f"Failed to decode pubsub envelope: {exc}.") from exc

    crash_ping = envelope.message.decode_crash_ping()

    # FIXME(bdanforth): CRINGE-370: Submit the crash ping to Antenna. For now,
    # this only checks that we can get the Glean client id from a crash ping.
    if crash_ping.client_info.client_id is None:
        LOGGER.warning(
            "Crash ping has no client id: document_id=%s.",
            envelope.message.attributes.document_id,
        )
    else:
        LOGGER.info(
            "Crash ping has a client id: glean_client_id=%s, document_id=%s.",
            crash_ping.client_info.client_id,
            envelope.message.attributes.document_id,
        )

    return {"msg": "ok"}
