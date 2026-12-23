"""Lightweight Vietnamese diversity checks, not an independent semantic verifier."""
import re
import unicodedata
from app.engine import ChatFailure
from app.studio import norm


class CandidateFailure(ChatFailure):
    def __init__(self, code, message):
        super().__init__(message, 502)
        self.code = code


FACETS = (
    ('height', r'chiều cao|độ cao|cao bao nhiêu'),
    ('width', r'chiều rộng|đường kính|rộng bao nhiêu'),
    ('weight', r'khối lượng|trọng lượng|nặng bao nhiêu'),
    ('date', r'niên đại|thế kỷ|thời kỳ|thuộc thời|từ năm|vào năm|năm nào|khi nào|năm\s+\d{3,4}'),
    ('decoration', r'hoa văn|họa tiết|trang trí|khắc chìm|khắc nổi'),
    ('material', r'chất liệu|vật liệu|làm từ|làm bằng gì|chế tác từ'),
    ('technique', r'kỹ thuật|phương pháp|bàn xoay|bằng cách nào|cách làm|quy trình'),
    ('purpose', r'công dụng|mục đích|dùng để|được dùng|dùng làm|sử dụng để|sử dụng vào|để làm gì'),
    ('origin', r'xuất xứ|nguồn gốc|sản xuất tại|chế tác tại|đến từ|vùng nào'),
    ('location', r'trưng bày tại|lưu giữ tại|bảo quản tại|đang ở đâu'),
    ('shape', r'hình dáng|hình dạng|dạng hình|miệng|thân|đáy|loe rộng|dáng tròn|hình bán nguyệt|hình trụ|hình chữ nhật|hình bầu dục'),
)
STOP = set('la co duoc cua va nay do cac mot nhung hien vat nao gi nhu the bao nhieu de lam bang tu su dung viec khi thi ve voi ky thuat phuong phap chat lieu vat cong muc dich che tac tao loai cach hinh dang'.split())
META = re.compile(r'^(?:đây là\s+)?(?:tư liệu giả lập|dữ liệu kiểm thử)|^không phải hồ sơ hiện vật thật|^lưu ý.*kiểm thử', re.I)
FOREIGN_WORDS = {
    'ceramic', 'metal', 'plastic', 'wood', 'water', 'yes', 'no', 'none',
    'artifact', 'object', 'material', 'made', 'from', 'what', 'which', 'where',
    'when', 'why', 'how', 'this', 'used', 'named',
}


def folded(text):
    text = norm(text).replace('chứa', 'đựng').replace('đ', 'd')
    return ''.join(char for char in unicodedata.normalize('NFD', text) if not unicodedata.combining(char))


def without_name(text, name):
    value = norm(text)
    return value.replace(norm(name), ' ') if name.strip() else value


def facet(text, name=''):
    value = without_name(text, name)
    return next((label for label, pattern in FACETS if re.search(pattern, value)), None)


def signature(text, name='', *, include_facet=True):
    topic = facet(text, name)
    words = set(re.findall(r'[a-z0-9]+', folded(text)))
    words -= STOP | set(re.findall(r'[a-z0-9]+', folded(name)))
    if include_facet and topic:
        words.add('facet_' + topic)
    return words


def similar(left, right):
    if not left or not right:
        return False
    return left == right or len(left & right) / len(left | right) >= .85


def questions_equivalent(left, right, name):
    return norm(left) == norm(right) or similar(signature(left, name), signature(right, name))


# Keep the whole historical sentence as evidence. Splitting a sentence at a
# comma can detach the subject from its period, trading route or findspot.
CAPITALIZED_WORD = r'[A-ZÀÁẢÃẠĂẰẮẲẴẶÂẦẤẨẪẬĐÈÉẺẼẸÊỀẾỂỄỆÌÍỈĨỊÒÓỎÕỌÔỒỐỔỖỘƠỜỚỞỠỢÙÚỦŨỤƯỪỨỬỮỰỲÝỶỸỴ][^\W\d_]*'
HISTORICAL_FACTS = (
    ('discoverers', r'(?:di tích|hiện vật|địa điểm)\s+(?:được|do)\s+(?:hai|2)\s+chuyên gia khảo cổ\s+(?:là\s+)?'
     r'((?:ông|bà)\s+' + CAPITALIZED_WORD + r'(?:\s+' + CAPITALIZED_WORD + r'){1,3}\s+và\s+(?:ông|bà)\s+'
     + CAPITALIZED_WORD + r'(?:\s+' + CAPITALIZED_WORD + r'){1,3})',
     'Theo tư liệu, những chuyên gia nào phát hiện di tích?',
     ('Ông Trần Văn Minh và bà Nguyễn Thị Hoa', 'Ông Lê Hoàng Nam và bà Phạm Thị Lan',
      'Ông Nguyễn Văn An và bà Trần Thị Mai')),
    ('discovery_year', r'(?:được\s+)?phát hiện\s+năm\s+(\d{4})\b',
     'Di tích được phát hiện vào năm nào theo tư liệu?', ('1983', '1984', '1986', '1987', '1990')),
    ('site_alias', r'(?:còn\s+(?:được\s+)?gọi\s+là|còn\s+có\s+tên\s+là)\s+([^.!?]+)',
     'Theo tư liệu, di tích còn được gọi bằng tên nào?',
     ('Gò Đống Đa', 'Gò Xéo', 'Gò Vấp', 'Gò Thành')),
    ('site_length', r'\bdài\s+(?:khoảng\s+)?(\d+(?:[,.]\d+)?\s*(?:m|km))\s+theo\s+hướng\s+',
     'Di tích có chiều dài khoảng bao nhiêu theo tư liệu?', ('500 m', '600 m', '900 m', '1 km', '2 km')),
    ('site_area', r'\bdiện\s+tích\s+(?:khảo\s+cổ\s+)?(?:khoảng\s+)?(\d+(?:[,.]\d+)?\s*(?:ha|m²|m2))\b',
     'Khu vực di tích có diện tích khoảng bao nhiêu?', ('1 ha', '3 ha', '5 ha', '10 ha')),
    ('site_elevation', r'\b(?:ở\s+)?độ\s+cao\s+(?:khoảng\s+)?(\d+(?:[,.]\d+)?\s*m)\s+so\s+với\s+mực\s+nước\s+biển',
     'Theo tư liệu, gò cao khoảng bao nhiêu so với mực nước biển?', ('1 m', '2 m', '4 m', '5 m', '10 m')),
    ('findspot', r'(?:tìm thấy|phát hiện)\s+(?:được\s+)?(?:trong|tại|ở)\s+'
     rf'((?:tàu cổ|tàu đắm|di chỉ|di tích|hang động)\s+(?-i:{CAPITALIZED_WORD}(?:[ -]{CAPITALIZED_WORD})*))',
     'Những hiện vật được nhắc đến trong tư liệu đã được tìm thấy ở đâu?',
     ('Thành nhà Hồ', 'Di chỉ Đồng Đậu', 'Hang Con Moong', 'Di tích Óc Eo')),
    ('trade_route', r'(?:thông qua|theo|qua)\s+(?:những |các )?'
     r'((?:tuyến (?:thương mại |giao thương )?)?(?:hàng hải|đường biển)(?: quốc tế)?)\b',
     'Sản phẩm trong tư liệu được trao đổi qua tuyến giao thương nào?',
     ('Tuyến đường bộ qua núi', 'Tuyến đường sông nội địa', 'Tuyến đường sắt', 'Tuyến hàng không')),
    ('motif', r'\b(?:ấm|bình|tượng|đèn|lọ|bát)\s+(?:có )?(?:hình|dáng)\s+'
     r'(chim phượng|phượng hoàng|chim uyên ương|uyên ương|sư tử|cá chép|rồng|voi|rùa|hổ)\b',
     'Con vật nào được dùng làm hình mẫu cho vật dụng trong tư liệu?',
     ('Cá chép', 'Hươu', 'Rùa', 'Voi', 'Hổ', 'Ngựa')),
    ('audience', r'\b(?:đến|tới|cho)\s+((?:công chúng|khách tham quan|du khách)\s+'
     r'(?:trong nước và quốc tế|quốc tế và trong nước|địa phương|quốc tế|trong nước))\b',
     'Tư liệu nhắc đến những ai là đối tượng được giới thiệu di sản?',
     ('Riêng hội đồng thẩm định', 'Chỉ các thợ phục chế', 'Riêng đoàn khảo cổ', 'Chỉ các nhà sưu tập')),
    ('ceramic_type', r'\b(?:dòng|loại|bình|ấm|đĩa|bát|lọ|chậu|tượng)\s+(gốm (?:hoa lam|men ngọc|hoa nâu|men trắng|men nâu|men rạn))\b',
     'Dòng gốm nào được nhấn mạnh trong tư liệu?',
     ('Gốm men ngọc', 'Gốm hoa nâu', 'Gốm men rạn', 'Gốm men trắng', 'Gốm men đen')),
    ('dynasty', r'(?:của|thuộc|vào|dưới)\s+(thời(?:\s+kỳ)?\s+(?:Lý\s*[–-]\s*Trần|Lý|Trần|Lê(?:\s+sơ|\s+Trung\s+hưng)?|Nguyễn|Mạc|Đinh|Tiền\s+Lê|Hồ|Tây\s+Sơn|Đông\s+Sơn|Chăm\s*pa|Óc\s+Eo))\b',
     'Theo tư liệu, hiện vật gắn với thời kỳ nào?',
     ('Thời nhà Nguyễn', 'Thời Tây Sơn', 'Thời Đông Sơn', 'Thời nhà Hồ', 'Thời nhà Mạc')),
    ('design_form', r'(?:thiết\s+kế|tạo\s+hình|mang\s+hình\s+ảnh|hình\s+tượng)\s+(đầu người,\s*thân chim|đầu rồng,\s*thân cá|đầu Makara|chim phượng|rồng và hoa văn mây|quy hạc|hoa sen|sư tử)\b',
     'Theo tư liệu, tạo hình đặc trưng của hiện vật mang hình ảnh nào?',
     ('Hình cá chép hóa rồng', 'Hình voi chiến bằng đồng', 'Hình lá trúc đơn giản', 'Hình tứ linh chạm lộng')),
    ('craft_assembly', r'\b(từng phần được làm riêng rồi ghép lại|các bộ phận được chế tác riêng rồi ghép lại|chế tác riêng rồi ghép lại|đúc đồng nguyên khối|đúc nguyên khối|chạm khắc thủ công|vuốt tay trên bàn xoay)\b',
     'Theo tư liệu, các bộ phận của hiện vật được tạo tác như thế nào?',
     ('Đúc khuôn công nghiệp hàng loạt', 'Ép máy liền khối không ghép nối', 'Cắt ghép bằng máy laser hiện đại', 'In 3D từ vật liệu tổng hợp')),
    ('ritual_function', r'\b((?:những\s+)?(?:buổi\s+lễ|hoạt\s+động\s+nghi\s+lễ|nghi\s+lễ)\s+cung\s+đình(?:\s+(?:hoặc|và)\s+(?:nghi\s+lễ\s+)?tôn\s+giáo)?|nghi\s+lễ\s+tôn\s+giáo|tín\s+ngưỡng\s+dân\s+gian|thờ\s+cúng\s+tổ\s+tiên)\b',
     'Theo tư liệu, hiện vật có thể từng gắn với hoạt động nào?',
     ('Hoạt động sản xuất công nghiệp', 'Sinh hoạt trao đổi thương mại hiện đại', 'Công cụ đo đạc hàng hải', 'Dụng cụ luyện kim thời chiến')),
    ('glaze_coat', r'(?:phủ\s+lớp|tráng\s+lớp|phủ|tráng)\s+(men ngọc trong suốt|men ngọc|men rạn|men trắng ngà|men nâu|men lam|sơn son thếp vàng)\b',
     'Theo tư liệu, bề mặt hiện vật được phủ lớp nào?',
     ('Phủ sơn công nghiệp bóng mờ', 'Tráng nhựa tổng hợp trong suốt', 'Mạ crôm chống gỉ', 'Phủ vecni nhân tạo')),
    ('owner_user', r'(?:từng được|được)\s+((?:ông|bà|đồng chí|anh hùng|chiến sĩ)\s+'
     rf'(?-i:{CAPITALIZED_WORD}(?: {CAPITALIZED_WORD}){{1,4}}))',
     'Theo tư liệu, hiện vật từng gắn liền với hoặc được ai sử dụng?',
     ('Ông Trần Văn Minh', 'Bà Nguyễn Thị Hoa', 'Ông Lê Hoàng Nam', 'Bà Phạm Thị Lan')),
    ('surface_condition', r'\b(?:dấu vết|tình trạng)\s+(nứt và mài mòn|mài mòn|oxy hóa|sứt mẻ|bạc màu|bong tróc)\b',
     'Bề mặt hiện vật có dấu vết tình trạng nào theo thời gian?',
     ('Phủ sơn mới hoàn toàn', 'Bọc nhựa tổng hợp', 'Mạ crôm sáng bóng', 'Đánh bóng công nghiệp')),
    ('culture', r'(?:thuộc|gắn với|đặc trưng của|truyền thống)\s+(văn hóa\s+'
     rf'(?-i:{CAPITALIZED_WORD}(?:[ -]{CAPITALIZED_WORD}){{0,3}}))',
     'Theo tư liệu, hiện vật thuộc nền văn hóa nào?',
     ('Văn hóa Phùng Nguyên', 'Văn hóa Đông Sơn', 'Văn hóa Sa Huỳnh', 'Văn hóa Óc Eo', 'Văn hóa Hòa Bình')),
    ('color', r'\b(màu\s+(?:vàng nâu nhạt|nâu tự nhiên|xanh lam|xanh ngọc|xanh lục|đỏ son|trắng ngà|nâu sẫm|nâu đỏ|vàng nhạt|xám trắng|đen bóng|vàng|nâu|xanh|trắng|đỏ|đen|xám))\b',
     'Theo tư liệu, hiện vật có màu sắc nào?',
     ('Màu tím sẫm', 'Màu hồng phấn', 'Màu cam huỳnh quang', 'Màu xanh dương đậm', 'Màu trắng bạc')),
    ('age_dating', r'\b((?:cách ngày nay\s+)?khoảng\s+\d[\d.,]*\s*(?:±\s*\d[\d.,]*\s*)?(?:năm|BP)|thế kỷ\s+[IVXLC]+(?:[–-][IVXLC]+)?)\b',
     'Theo tư liệu, niên đại được nhắc đến là khoảng thời gian nào?',
     ('Khoảng 50 năm gần đây', 'Thế kỷ XXI', 'Khoảng 100 năm', 'Đầu thế kỷ XX')),
)


def all_historical_guidances(quote):
    results = []
    seen_topics = set()
    for topic, pattern, question, alternatives in HISTORICAL_FACTS:
        if topic in seen_topics:
            continue
        match = re.search(pattern, quote, re.I)
        if match:
            answer = match.group(1).strip().rstrip(' ,;')
            pool = [value for value in alternatives if norm(value) not in norm(quote) and norm(value) != norm(answer)]
            if len(pool) >= 3:
                seen_topics.add(topic)
                results.append({'topic': topic, 'question': question, 'answer': answer, 'distractors': pool})
    return results


def historical_guidance(quote):
    matches = all_historical_guidances(quote)
    return matches[0] if matches else None


HISTORICAL_QUESTIONS = (
    ('findspot', r'ở đâu|tại đâu|địa điểm nào|nơi nào|tàu (?:cổ|đắm) nào'),
    ('trade_route', r'(?:tuyến|con đường|đường|hình thức vận chuyển)[^?]{0,35} nào'),
    ('motif', r'(?:con vật|loài|linh vật|động vật|hình tượng) nào|hình (?:con |loài )?gì'),
    ('audience', r'công chúng nào|những ai|đối tượng nào|đến ai|tới ai|cho ai'),
    ('ceramic_type', r'(?:dòng|loại) gốm (?:nào|gì)'),
    ('dynasty', r'(?:thời kỳ|triều đại|giai đoạn|thời) nào'),
    ('design_form', r'tạo hình[^?]{0,35}(?:nào|gì)|mang hình ảnh nào'),
    ('craft_assembly', r'tạo tác như thế nào|bộ phận[^?]{0,35}(?:như thế nào|ra sao)'),
    ('ritual_function', r'gắn với hoạt động nào|hoạt động (?:nào|gì)|nghi lễ nào'),
    ('glaze_coat', r'phủ lớp nào|lớp men (?:nào|gì)'),
    ('owner_user', r'(?:được ai|gắn (?:với|liền với) ai|ai (?:đã |từng )?sử dụng|của ai|người nào)'),
    ('surface_condition', r'(?:dấu vết|tình trạng|bề mặt)[^?]{0,35}(?:nào|gì|ra sao)'),
    ('culture', r'văn hóa (?:nào|gì)|thuộc (?:nền )?văn hóa'),
    ('color', r'màu (?:sắc )?(?:nào|gì)'),
    ('age_dating', r'niên đại|thời gian nào|khoảng bao nhiêu năm|thế kỷ nào|bao nhiêu năm'),
)


def _basic_guidance(name, quote):
    topic = facet(quote, name)
    stems = {
        'purpose':f'Theo tư liệu, {name} được dùng để làm gì?',
        'material':f'Theo tư liệu, {name} được làm từ chất liệu gì?',
        'technique':f'Theo tư liệu, {name} được chế tác bằng kỹ thuật gì?',
        'decoration':f'Theo tư liệu, {name} có họa tiết hoặc cách trang trí nào?',
        'shape':f'Theo tư liệu, hình dáng của {name} có đặc điểm gì?',
    }
    if topic == 'shape' and norm(quote).startswith('miệng'):
        stems['shape']=f'Theo tư liệu, miệng của {name} có đặc điểm gì?'
    patterns = {
        'purpose':r'(?:dùng|sử dụng) (?:để|làm)\s+(.+?)(?=[,;.!?]|$)',
        'material':r'(?:(?:chất liệu|vật liệu)\s*(?:là|:)|(?:làm|chế tác)\s+(?:từ|bằng))\s*(.+?)'
            r'(?=\s+(?:được\s+)?(?:dùng|sử dụng|có|gồm|và|nhưng|trong|theo)\b|[,;.!?]|$)',
        'technique':r'(?:kỹ thuật|phương pháp)\s+(.+?)(?=[,;.!?]|$)',
        'decoration':r'(?:hoa văn|họa tiết)\s+(.+?)(?=[,;.!?]|$)',
        'shape':r'\b(loe rộng|hình bán nguyệt|hình chữ nhật|hình bầu dục|hình trụ dài|hình trụ|hình cầu|hình hộp|hình nón|hình vuông|hình tròn|dáng tròn)\b',
    }
    match=re.search(patterns.get(topic,r'(?!)'),quote,re.I)
    answer=match.group(1).strip().rstrip('.!?') if match else None
    pools = {
        'purpose':['Nấu cơm','Dệt vải','Ghi chép','Thắp sáng','Đựng thóc'],
        'material':['Gỗ','Đồng','Sắt','Nhựa','Thủy tinh','Đá'],
        'technique':['Đúc khuôn','Nặn tay','Chạm khắc','Rèn thủ công','Thổi thủy tinh','In máy'],
        'decoration':['Khắc nổi','In nổi','Đắp nổi','Dát vàng','Không trang trí'] if answer and 'khắc' in norm(answer)
            else ['Hình chim','Hình lá','Cánh sen','Sóng nước','Hình mặt trăng'],
        'shape':['Thu hẹp','Thẳng đứng','Khép kín','Bịt kín','Hình vuông'] if answer and 'loe' in norm(answer)
            else ['Hình cầu','Hình hộp','Hình nón','Hình trụ','Hình chóp','Hình vuông'],
    }
    pool=[value for value in pools.get(topic,[]) if norm(value) not in norm(quote)
        and (not answer or norm(value)!=norm(answer))]
    # Never constrain distractors when no answer span was extracted: forcing a
    # shape/material distractor pool on an unconstrained answer rejects valid drafts.
    return {'topic':topic,'question':stems.get(topic),'answer':answer,'distractors':pool if (answer and len(pool)>=3) else []}


def question_guidance(name, quote):
    historical = historical_guidance(quote)
    if historical:
        return historical
    return _basic_guidance(name, quote)


def all_fact_guidances(name, quote):
    """Return every distinct verifiable fact guidance present in a compound sentence."""
    items = list(all_historical_guidances(quote))
    seen_topics = {item['topic'] for item in items}
    seen_answers = {norm(item['answer']) for item in items if item.get('answer')}
    basic = _basic_guidance(name, quote)
    if (basic.get('answer') and len(basic.get('distractors', [])) >= 3
            and basic['topic'] not in seen_topics and norm(basic['answer']) not in seen_answers):
        items.append(basic)
    return items


# For common, explicitly extractable archaeological facts, asking the model to
# restate a fixed question only adds latency and creates another rejection path.
# The answer and evidence still come verbatim from the reviewed source, and the
# normal draft and diversity validators still run before a question is accepted.
DETERMINISTIC_HISTORICAL_TOPICS = {topic for topic, *_ in HISTORICAL_FACTS}


def validate_language(candidate, source, name):
    if re.search(r'^(?:what|which|where|how|when|why|is|are|does|do|the|this|that)\b',without_name(candidate['question'],name)):
        raise CandidateFailure('language','Câu hỏi phải viết bằng tiếng Việt, không dùng câu hỏi tiếng Anh.')
    for text in [candidate['question'],*candidate['options']]:
        if any(char.isalpha() and 'LATIN' not in unicodedata.name(char,'') and char not in source+name for char in text):
            raise CandidateFailure('language','Chỉ viết tiếng Việt; không chèn chữ Trung Quốc hoặc ký tự ngôn ngữ khác không có trong nguồn.')
        words=set(re.findall(r'[a-z]+',folded(text)))
        if any(word in words and word not in folded(source+' '+name).split() for word in FOREIGN_WORDS):
            raise CandidateFailure('language','Viết câu hỏi và lựa chọn bằng tiếng Việt, không dịch lựa chọn sang tiếng Anh.')


def split_passages(source):
    chunks = []
    for sentence in re.split(r'(?<=[.!?。！？])\s+|\n+|;\s*', source):
        sentence = sentence.strip()
        sentence = re.sub(r'^(?:[-•*]\s+|\d{1,2}[.)]\s+)', '', sentence)
        if not sentence or META.search(sentence):
            continue
        clauses = re.split(r'(?<!\d),(?!\d)\s*|\s+và\s+', sentence)
        substantial_clauses = len(clauses) >= 2 and all(len(part.strip().split()) >= 4 for part in clauses)
        pieces = clauses if substantial_clauses and not historical_guidance(sentence) and sum(facet(part) is not None for part in clauses) >= 2 else [sentence]
        for piece in pieces:
            piece = piece.strip()
            while len(piece) > 1000:
                boundary = piece.rfind(' ', 0, 950)
                boundary = boundary if boundary >= 6 else 950
                part, piece = piece[:boundary].strip(), piece[boundary:].strip()
                if len(part) >= 6:
                    chunks.append(part)
            if len(piece) >= 6:
                chunks.append(piece)
    return list({norm(part): part for part in chunks}.values())


def evidence_order(passages, name, excluded):
    guidance = [question_guidance(name, quote) for quote in passages]
    unique = []
    for index, quote in enumerate(passages):
        topic, tokens = guidance[index]['topic'], signature(quote, name)
        if any(topic == guidance[other]['topic'] and similar(tokens, signature(passages[other], name)) for other in unique):
            continue
        unique.append(index)
    # Prefer different topics first, while retaining the remaining usable facts.
    primary, remaining, topics = [], [], set()
    for index in sorted(unique, key=lambda i: not (guidance[i]['answer'] and guidance[i]['distractors'])):
        topic = guidance[index]['topic']
        if topic is None or topic not in topics:
            primary.append(index)
            if topic: topics.add(topic)
        else:
            remaining.append(index)
    order = primary + remaining
    if order:
        offset = len(excluded) % len(order)
        order = order[offset:] + order[:offset]
    return order


class DiversityGuard:
    def __init__(self, name, excluded):
        self.name, self.excluded, self.accepted = name, list(excluded), []

    def accept(self, candidate, *, source_topic=None):
        question = candidate['question']
        quote = candidate['evidenceQuote']
        answer = candidate['options'][candidate['correctIndex']]
        validate_language(candidate,quote,self.name)
        if source_topic is None:
            source_topic = question_guidance(self.name, quote)['topic']
        question_text = without_name(question, self.name)
        question_topic = facet(question, self.name)
        if source_topic in {topic for topic, _ in HISTORICAL_QUESTIONS}:
            question_topic = next((topic for topic, pattern in HISTORICAL_QUESTIONS
                                   if re.search(pattern, question_text)), question_topic)
            if norm(answer) in norm(question):
                raise CandidateFailure('answer_in_question', 'Câu hỏi đã tiết lộ đáp án. Hãy hỏi về dữ kiện mà không nhắc tên đáp án.')
        if re.search(r'không (?:được|phải|dùng|có|là|đúng)|ngoại trừ|khẳng định sai', without_name(question, self.name)):
            raise CandidateFailure('negative_question', 'Hãy hỏi khẳng định, tránh câu phủ định hoặc ngoại trừ.')
        if re.search(r'(?:không|chưa)\s*[?？]?\s*$',norm(question)) or re.search(r'phải chăng|có đúng là|có phải là',norm(question)):
            raise CandidateFailure('yes_no_question','Không hỏi Có/Không; hãy hỏi trực tiếp về công dụng, chất liệu hoặc đặc điểm được giao.')
        if source_topic and question_topic and source_topic != question_topic:
            raise CandidateFailure('wrong_topic', 'Câu hỏi đang hỏi chủ đề khác với dữ kiện được giao; hãy hỏi đúng dữ kiện mục tiêu.')
        if any(questions_equivalent(question, previous, self.name) for previous in self.excluded):
            raise CandidateFailure('duplicate_question', 'Câu hỏi trùng hoặc quá giống câu đã có; cần hỏi một dữ kiện khác.')
        answer_key = signature(answer, include_facet=False)
        for old, old_topic, old_answer in self.accepted:
            if questions_equivalent(question, old['question'], self.name):
                raise CandidateFailure('duplicate_question', 'Câu hỏi chỉ đổi cách diễn đạt của câu đã có.')
            if (source_topic == old_topic or not source_topic or not old_topic) and similar(answer_key, old_answer):
                raise CandidateFailure('duplicate_fact', 'Câu hỏi đang lặp lại cùng đáp án và chủ đề đã khai thác.')
        self.accepted.append((candidate, source_topic, answer_key))
