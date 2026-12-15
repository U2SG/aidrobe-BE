import ag_ui.Events.Event
import durable.agui.v1.Envelope.DurableEventFrame
import java.io.File
import java.nio.ByteBuffer

private fun unframe(file: File): ByteArray {
    val data = ByteBuffer.wrap(file.readBytes())
    require(data.int == data.remaining())
    return ByteArray(data.remaining()).also { data.get(it) }
}

fun main(args: Array<String>) {
    val contracts = File(args[0])
    val output = File(args[1])
    val wire = contracts.resolve("fixtures/wire")
    val digest = contracts.resolve("ag-ui/1.0/schema.sha256").readText().trim()
    val inner = unframe(wire.resolve("standard.bin"))
    val envelope = DurableEventFrame.parseFrom(unframe(wire.resolve("durable.bin")))
    check(envelope.envelopeVersion == 1 && envelope.seqId == 9007199254740993L)
    check(envelope.schemaDigest == digest && envelope.runId == "r1" && envelope.threadId == "t1")
    check(envelope.aguiEventProtobuf.toByteArray().contentEquals(inner))
    check(Event.parseFrom(inner).runStarted.runId == "r1")

    val files = contracts.resolve("ag-ui/1.0/canonical-fixtures/bytes").listFiles()!!.filter { it.extension == "bin" }
    check(files.size == 98)
    for (file in files) {
        val expected = file.name.substringBefore("Event__").lowercase()
        val event = Event.parseFrom(file.readBytes())
        val actual = event.eventCase.name.replace("_", "").lowercase()
        check(expected == actual) { file.name }
        output.resolve(file.name).writeBytes(event.toByteArray())
    }
}
