MULTIPART = 'Content-Type: multipart/mixed; boundary="b{i}"\n\n--b{i}\n{raw}\n--b{i}--\n'
RFC822 = "Content-Type: message/rfc822\n\n{raw}"
# A digest's parts default to message/rfc822, so each level nests twice.
DIGEST = 'Content-Type: multipart/digest; boundary="b{i}"\n\n--b{i}\n\n{raw}\n--b{i}--\n'


def nested(depth: int, wrapper: str = MULTIPART) -> str:
    raw = "Content-Type: text/plain\n\nx"
    for i in range(depth):
        raw = wrapper.format(i=i, raw=raw)
    return "Message-ID: <deep@x>\n" + raw
