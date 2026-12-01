import re
import unicodedata
from decimal import Decimal


def _plain_words(message: str) -> str:
    plain = ''.join(ch for ch in unicodedata.normalize('NFD', message.casefold())
                    if unicodedata.category(ch) != 'Mn').replace('đ', 'd')
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', plain).split())


def beginner_hoodie_question(message: str) -> bool:
    """Recognize general advice; let the model handle extra shopping constraints."""
    plain = _plain_words(message)
    budget = r'(?:budget friendly|affordable|low cost|gia re|gia mem|tiet kiem)'
    hoodie = r'(?:hoodie|hoodies|ao hoodie|ao ni co mu)'
    beginner = r'(?:beginner|beginners|a beginner|nguoi moi(?: bat dau)?)'
    return bool(re.fullmatch(
        rf'(?:co |tu van |goi y )?{hoodie}(?: nao)? {budget} cho {beginner}(?: khong)?|'
        rf'(?:can you recommend |can you suggest |recommend |suggest |any |are there any |is there an? )?'
        rf'{budget} {hoodie} for {beginner}',
        plain,
    ))


def is_premium_followup(message: str) -> bool:
    return bool(re.fullmatch(
        r'(?:ban co the |hay |thu )?so sanh (?:voi |no voi )?(?:mot )?'
        r'(?:(?:lua chon|mau|loai) )?(?:premium|cao cap) hon(?: duoc khong| khong| giup minh)?|'
        r'(?:can you |could you |please )?compare (?:it |that |this )?with (?:a )?(?:more )?premium (?:option|alternative|hoodie)',
        _plain_words(message),
    ))


def white_tshirt_question(message: str) -> bool:
    return bool(re.fullmatch(
        r'(?:co |tim |goi y )?(?:mau )?(?:ao thun|ao phong) (?:mau )?trang(?: nao)?(?: dep(?: dep)?)?(?: khong)?|'
        r'(?:any |recommend |suggest |can you recommend )?(?:a )?(?:nice )?white (?:t shirts?|tees?)',
        _plain_words(message),
    ))


def is_us_market_followup(message: str) -> bool:
    return bool(re.fullmatch(
        r'(?:(?:(?:minh|toi|em) )?ban (?:o |tai |cho )?)?(?:thi truong )?(?:my|hoa ky|us|usa)(?: a| nha)?|'
        r'(?:(?:i sell|i m selling|selling) in (?:the )?)?(?:us|usa|united states)',
        _plain_words(message),
    ))


_CATALOG_TYPES = {'ao thun': 't-shirt', 'ao phong': 't-shirt', 't shirt': 't-shirt', 't shirts': 't-shirt',
                  'hoodie': 'hoodie', 'hoodies': 'hoodie', 'ao hoodie': 'hoodie',
                  'coc': 'mug', 'ly': 'mug', 'mug': 'mug', 'mugs': 'mug'}
_CATALOG_COLORS = {'trang': 'White', 'den': 'Black', 'do': 'Red', 'hong': 'Pink', 'vang': 'Yellow',
                   'xanh duong': 'Blue', 'xanh la': 'Green', 'xanh la cay': 'Green', 'xanh navy': 'Navy',
                   **{color.lower(): color for color in ('White', 'Black', 'Red', 'Pink', 'Yellow', 'Blue', 'Green', 'Navy')}}
_KIND = '|'.join(_CATALOG_TYPES)
_COLOR = '|'.join(_CATALOG_COLORS)


def catalog_request(message: str, previous=()) -> dict | None:
    """Only bypass the model when every word of a simple catalog request is understood."""
    plain = _plain_words(message)
    match = re.fullmatch(
        rf'(?:(?:tim|cho xem|goi y|co) )?(?:mau )?(?P<kind>{_KIND})'
        rf'(?: (?:mau )?(?P<color>{_COLOR}))?(?: nao)?(?: dep(?: dep)?)?(?P<budget> gia re)?(?: khong)?', plain)
    if not match:
        match = re.fullmatch(
            rf'(?:(?:show me|find|any|recommend) )?(?P<budget>cheap |affordable )?'
            rf'(?:(?P<color>{_COLOR}) )?(?P<kind>{_KIND})', plain)
    if match:
        category = _CATALOG_TYPES[match['kind']]
        criteria = {'category': category, 'single_recommendation': True}
        if category in ('t-shirt', 'hoodie'):
            criteria['adult_only'] = True
        if match['color']:
            criteria['color'] = _CATALOG_COLORS[match['color']]
        if match['budget']:
            criteria['prefer_budget'] = True
        return criteria
    if previous and (followup := re.fullmatch(
        rf'(?:con |doi sang |what about |how about )?(?:mau )?({_COLOR})(?: thi sao| thi sao nhi)?', plain
    )):
        criteria = catalog_request(previous[-1], previous[:-1])
        if criteria:
            return {**criteria, 'color': _CATALOG_COLORS[followup[1]]}
    return None


def simple_catalog_answer(result: dict, language: str) -> str:
    product = next((item for item in result.get('results', []) if item.get('variants')), None)
    vi = language == 'vi'
    if not product:
        if result.get('code'):
            return ('Mình chưa đọc được danh mục lúc này. Bạn thử lại sau một lát nhé.' if vi
                    else 'The catalog is temporarily unavailable. Please try again shortly.')
        return ('Mình chưa thấy mẫu khớp trong danh mục vừa tra. Bạn muốn thử màu hoặc loại sản phẩm nào khác?'
                if vi else 'I couldn’t find a matching variant. Would you like to try another color or product type?')
    variant = product['variants'][0]
    code = variant['sku_code']
    name = product['name']
    price = variant.get('price')
    if vi:
        reason = (f'Giá gốc của mã `{code}` là **{price} USD**.' if price is not None
                  else f'Danh mục có mã `{code}`, giá gốc chưa được ghi.')
        return _advice_sections(language, f'Mình gợi ý **{name}**.', reason,
                                'Phí giao phụ thuộc vào nơi nhận. Bạn có thể kiểm tra biến thể trong thẻ sản phẩm.',
                                'Bạn định giao đến thị trường nào?')
    reason = (f'The base price for `{code}` is **{price} USD**.' if price is not None
              else f'The catalog lists `{code}` without a base price.')
    return _advice_sections(language, f'I’d suggest **{name}**.', reason,
                            'Shipping depends on the destination. You can check the variant in the product card.',
                            'Which market will you ship to?')


def _sample_price(product, language):
    sku = product['variants'][0]
    price = f"{Decimal(str(sku['price'])):.2f}"
    return (f"{price.replace('.', ',')} USD/áo" if language == 'vi' else f"${price} USD per hoodie"), sku['sku_code']


def _advice_sections(language, recommendation, reasoning, tradeoff, question):
    headings = ('Đề xuất', 'Lý do', 'Điểm đánh đổi') if language == 'vi' else ('Recommendation', 'Reasoning', 'Trade-off')
    return '\n\n'.join([*(f'**{heading}**\n\n{text}' for heading, text in zip(headings, (recommendation, reasoning, tradeoff))), question])


def white_tshirt_recommendation(result: dict, language: str, *, us_market: bool) -> str:
    choices = result.get('results', [])
    if not choices:
        if result.get('code') == 'CATALOG_UNAVAILABLE':
            return ('Catalog đang đồng bộ. Mình sẽ tra được mẫu trắng khi dữ liệu sẵn sàng.' if language == 'vi'
                    else 'The catalog is syncing. White T-shirts can be checked once it is ready.')
        if result.get('code'):
            return ('Mình chưa tra được catalog lúc này. Bạn thử lại sau một lát nhé.' if language == 'vi'
                    else 'The catalog lookup is temporarily unavailable. Please try again shortly.')
        return ('Mình chưa tìm thấy mẫu áo thun unisex có biến thể trắng trong phạm vi vừa tra.' if language == 'vi'
                else 'I could not verify a white unisex T-shirt in the catalog selection I searched.')

    product = choices[0]
    sku = product['variants'][0]
    if language == 'vi':
        market = ' cho thị trường Mỹ' if us_market else ''
        price = f" với giá gốc **{sku['price']} USD/áo**" if sku.get('price') else ''
        return _advice_sections(language,
            f"Mình gợi ý **{product['name']}** màu trắng{market}.",
            f"Màu trắng dễ phối với thiết kế chữ hoặc hình nhiều màu. Catalog có mã `{sku['sku_code']}`{price}.",
            'Giá gốc chưa gồm phí giao. Bạn có thể chọn biến thể theo size và xưởng rồi kiểm tra khả dụng trong thẻ sản phẩm.',
            'Bạn đang nhắm size nào?' if us_market else 'Bạn định bán ở thị trường nào?')
    market = ' for the US market' if us_market else ''
    price = f" at a base price of **{sku['price']} USD**" if sku.get('price') else ''
    return _advice_sections(language,
        f"I’d suggest **{product['name']}** in white{market}.",
        f"White gives text and colorful designs a clean background. The catalog lists `{sku['sku_code']}`{price}.",
        'Shipping is separate. Use the product card to pick the size and print provider and check availability.',
        'Which size are you looking for?' if us_market else 'Which market are you selling in?')


def premium_hoodie_comparison(result: dict, language: str) -> str:
    if result.get('code') == 'CATALOG_UNAVAILABLE':
        return ('Catalog chưa đồng bộ nên mình chưa đối chiếu được hai mẫu và giá.' if language == 'vi'
                else 'The catalog is still syncing, so I cannot verify both hoodies and their prices yet.')
    choices = result.get('results', [])
    if len(choices) < 2:
        return ('Mình chưa tìm được mẫu được catalog ghi là cao cấp với giá để so trực tiếp. Bạn bán ở thị trường nào?'
                if language == 'vi' else 'I could not verify a priced premium option to compare. Which market are you selling in?')
    original, premium = choices
    base_price, base_code = _sample_price(original, language)
    premium_price, premium_code = _sample_price(premium, language)
    gap = Decimal(str(premium['variants'][0]['price'])) - Decimal(str(original['variants'][0]['price']))
    if language == 'vi':
        gap_vi = f'{gap:.2f}'.replace('.', ',')
        return _advice_sections(language,
            f"Nếu bạn vẫn đang thử mẫu bán đầu tiên, mình sẽ giữ **{original['name']}**. "
            f"Nếu muốn thử dòng cao cấp, có thể cân nhắc **{premium['name']}**.",
            f"Mẫu ban đầu có giá gốc **{base_price}** ở mã `{base_code}`. Mẫu cao cấp có giá gốc **{premium_price}** "
            f"ở mã `{premium_code}`, chênh **{gap_vi} USD/áo**. Nếu chưa chắc khách sẽ trả thêm, "
            'mình sẽ dành khoản chênh để thử thiết kế khác.',
            'Hai mức giá đều chưa gồm phí giao. Danh mục chưa đủ thông tin để kết luận mẫu cao cấp mềm hơn hoặc bền hơn. '
            'Nếu chất áo là lý do bạn muốn nâng cấp, nên xem mẫu thực tế trước khi chốt.',
            'Bạn định bán ở thị trường nào? Mình có thể giúp bạn so tiếp phần phí giao.')
    return _advice_sections(language,
        f"I’d keep **{original['name']}** for a first test. If you want a premium line, consider **{premium['name']}**.",
        f"The original costs **{base_price}** for `{base_code}`. The premium option costs **{premium_price}** for "
        f"`{premium_code}`, a difference of **${gap:.2f} per hoodie**. If you haven’t tested what customers will pay, I’d put the difference toward testing more designs.",
        'Both prices exclude shipping. The catalog does not establish which feels softer or lasts longer, so compare samples if fabric quality is what matters to you.',
        'Which market are you selling in? That will help narrow down the shipping costs.')


def gross_margin_definition(message: str, language: str) -> str | None:
    plain = _plain_words(message)
    if not re.fullmatch(
        r'(?:toi moi ban )?(?:gross margin|bien loi nhuan gop) (?:nghia )?la gi(?: trong (?:pod|in theo yeu cau))?|'
        r'what is gross margin(?: in (?:pod|print on demand))?', plain,
    ):
        return None
    if language == 'vi':
        return ('**Biên lợi nhuận gộp** là phần trăm doanh thu còn lại sau khi trừ giá vốn hàng bán. '
                'Ví dụ, nếu bạn bán một áo với giá 25 USD và giá vốn là 15 USD, '
                'bạn còn 10 USD lợi nhuận gộp, tương đương **40%** giá bán. '
                'Khi tính cho cửa hàng, hãy dùng các chi phí trực tiếp thực tế của đơn để xác định giá vốn.')
    return ('**Gross margin** is the percentage of revenue left after direct costs. '
            'For example, a shirt that sells for $25 and has $15 in direct costs leaves $10 in gross profit, '
            'or a **40% gross margin**. Use your actual direct costs when calculating it for your store.')


def hoodie_recommendation(result: dict, language: str) -> str:
    choices = result.get('results', [])
    if not choices:
        unavailable = result.get('code') == 'CATALOG_UNAVAILABLE'
        if language == 'vi':
            return ('Catalog chưa đồng bộ, nên mình chưa kiểm tra được mẫu áo và giá.' if unavailable
                    else 'Mình chưa thấy mẫu áo nỉ có mũ phù hợp có giá được ghi trong catalog. Bạn định bán ở thị trường nào?')
        return ('The catalog is still syncing, so I cannot verify hoodie options and prices yet.' if unavailable
                else 'I could not find a suitable hoodie with a catalog price. Which market are you selling in?')

    item = choices[0]
    name = item['name']
    price, sku = _sample_price(item, language)
    if language == 'vi':
        return _advice_sections(language,
            f"Nếu mới bán, mình sẽ bắt đầu với **{name}**. Dáng cơ bản dễ dùng để thử một vài thiết kế đầu tiên.",
            f"Mã `{sku}` có giá gốc **{price}**, chưa gồm phí giao. Bạn có thể thử xem mẫu nào có người mua trước khi bỏ thêm tiền cho dòng áo cao cấp.",
            'Nếu khách của bạn quan tâm độ mềm hoặc phom áo, nên đặt mẫu để kiểm tra trước. Giá gốc thấp cũng cần đi cùng phí giao phù hợp thì mới dễ giữ lời.',
            'Bạn định bán ở thị trường nào để mình kiểm tra phí giao và phiên bản phù hợp?'
        )
    return _advice_sections(language,
        f"I’d start with **{name}**. A basic cut gives you a practical starting point for your first designs.",
        f"SKU `{sku}` costs **{price}** before shipping. You can test what sells before spending more on a premium hoodie.",
        'Order a sample if softness or fit matters to your customers. Factor in shipping to see what margin you actually have.',
        'Which market are you selling in? I can check the relevant version and shipping cost.'
    )
