"""Model-specific, server-validated generation controls shared by preview and send."""
from dataclasses import replace
import re

# Built-in preset IDs from OpenAI and OpenRouter speech catalogs. Custom
# Mistral voice IDs are validated separately and are not restricted to this list.
VOICES = {
    "gpt-4o-mini-tts": """
        alloy ash ballad coral echo fable nova onyx sage shimmer verse marin cedar
        """.split(),
    "qwen/qwen-audio-3.1-tts-flash": """
        Abby_v3.1 andi_v3.1 Andy_v3.1 anmingyuan_v3.1 Annie_v3.1 anruorou_v3.1 anxiaolan_v3.1 anyuqing_v3.1
        Ava_v3.1 baianran_v3.1 baiqinglan_v3.1 Beth_v3.1 Betty_v3.1 Brian_v3.1 Cally_v3.1 Cindy_v3.1
        David_v3.1 Donna_v3.1 Emily_v3.1 Eric_v3.1 guyunshu_v3.1 huozhuoshi_v3.1 libai_v3.1 linxiaoling_v3.1
        longanchong_v3.1 longanfengyue_v3.1 longanhuan_v3.1 longanlang_v3.1 longanli_v3.1 longanlingxi_v3.1
        longanlingxin_v3.1 longanwen_v3.1 longanya_v3.1 longanyang_v3.1 longanyuanfei_v3.1 longanzhi_v3.1
        longcheng_v3.1 longfeifei_v3.1 longhan_v3.1 longhao_v3.1 longhua_v3.1 longhuohuo_v3.1
        longjielidou_v3.1 longjin_v3.1 longjing_v3.1 longke_v3.1 longlaotie_v3.1 longling_v3.1 longmiao_v3.1
        longnan_v3.1 longniuniu_v3.1 longpaopao_v3.1 longqiang_v3.1 longsanshu_v3.1 longshanshan_v3.1
        longshao_v3.1 longshu_v3.1 longshuo_v3.1 longtian_v3.1 longwan_v3.1 longxiaobai_v3.1
        longxiaocheng_v3.1 longxiaoxia_v3.1 longxing_v3.1 longyan_v3.1 longyingtao_v3.1 longyuan_v3.1
        longyue_v3.1 longze_v3.1 longzhe_v3.1 loongbella_v3.1 loongstella_v3.1 Luca_v3.1 Luna_v3.1
        qiaoxiaojiao_v3.1 qwen-audio-3.1-tts-flash-aava_fi qwen-audio-3.1-tts-flash-alba_ca
        qwen-audio-3.1-tts-flash-albor_es qwen-audio-3.1-tts-flash-arai_kk qwen-audio-3.1-tts-flash-aruna_si
        qwen-audio-3.1-tts-flash-aube_fr qwen-audio-3.1-tts-flash-aurora_pt_br
        qwen-audio-3.1-tts-flash-ausra_lt qwen-audio-3.1-tts-flash-ava_fa qwen-audio-3.1-tts-flash-avgi_el
        qwen-audio-3.1-tts-flash-ayalguu_mn qwen-audio-3.1-tts-flash-bayu_ms
        qwen-audio-3.1-tts-flash-birk_da qwen-audio-3.1-tts-flash-birta_is
        qwen-audio-3.1-tts-flash-bituon_ceb qwen-audio-3.1-tts-flash-brisa_es_mx
        qwen-audio-3.1-tts-flash-dao_lo qwen-audio-3.1-tts-flash-deniz_tr qwen-audio-3.1-tts-flash-drita_sq
        qwen-audio-3.1-tts-flash-embun_id qwen-audio-3.1-tts-flash-farol_pt
        qwen-audio-3.1-tts-flash-glimma_sv qwen-audio-3.1-tts-flash-hajnal_hu
        qwen-audio-3.1-tts-flash-haneul_ko qwen-audio-3.1-tts-flash-hiraya_tl
        qwen-audio-3.1-tts-flash-ishiq_az qwen-audio-3.1-tts-flash-iskra_sk
        qwen-audio-3.1-tts-flash-jasna_sr qwen-audio-3.1-tts-flash-jitrenka_cs
        qwen-audio-3.1-tts-flash-kiran_ne qwen-audio-3.1-tts-flash-layaung_my
        qwen-audio-3.1-tts-flash-lente_af qwen-audio-3.1-tts-flash-lerche_de
        qwen-audio-3.1-tts-flash-linde_nl qwen-audio-3.1-tts-flash-lipa_hr qwen-audio-3.1-tts-flash-lumen_la
        qwen-audio-3.1-tts-flash-luys_hy qwen-audio-3.1-tts-flash-may_vi qwen-audio-3.1-tts-flash-nagi_ja
        qwen-audio-3.1-tts-flash-naseem_ar qwen-audio-3.1-tts-flash-nila_ta
        qwen-audio-3.1-tts-flash-nilaav_ml qwen-audio-3.1-tts-flash-nuru_sw qwen-audio-3.1-tts-flash-or_he
        qwen-audio-3.1-tts-flash-rasa_lv qwen-audio-3.1-tts-flash-romduol_km
        qwen-audio-3.1-tts-flash-rugiada_it qwen-audio-3.1-tts-flash-sade_et
        qwen-audio-3.1-tts-flash-sahar_ur qwen-audio-3.1-tts-flash-sailom_th
        qwen-audio-3.1-tts-flash-senin_ro qwen-audio-3.1-tts-flash-solglimt_nn
        qwen-audio-3.1-tts-flash-staer_lb qwen-audio-3.1-tts-flash-svar_hi
        qwen-audio-3.1-tts-flash-tsiskari_ka qwen-audio-3.1-tts-flash-vedrina_bs
        qwen-audio-3.1-tts-flash-vennela_te qwen-audio-3.1-tts-flash-veter_ru
        qwen-audio-3.1-tts-flash-zarja_sl qwen-audio-3.1-tts-flash-zerniq_mt
        qwen-audio-3.1-tts-flash-zetwal_crs qwen-audio-3.1-tts-flash-zora_bg
        qwen-audio-3.1-tts-flash-zoria_uk qwen-audio-3.1-tts-flash-zorka_be
        qwen-audio-3.1-tts-flash-zorza_pl wenhuaiqing_v3.1 wenhuaizhi_v3.1 xiaoxingzhi_v3.1 xiaxiaochen_v3.1
        xieshurou_v3.1 xunanchuan_v3.1 xuxiaoqiao_v3.1 xuyanchu_v3.1 xuyuyuan_v3.1 yeqinghe_v3.1
        yezhiqing_v3.1 yunhuanhuan_v3.1 yuxiaoyun_v3.1
        """.split(),
    "mistralai/voxtral-mini-tts-3-1": """
        voice_3150 voice_478 voice_447 voice_485 en_paul_sad en_paul_neutral en_paul_happy
        en_paul_frustrated en_paul_excited en_paul_confident en_paul_cheerful en_paul_angry
        voice_3149 voice_3147 voice_591 voice_590 voice_1788 voice_1787 voice_1786
        gb_oliver_neutral gb_jane_sarcasm gb_jane_confused gb_oliver_sad gb_oliver_excited
        gb_oliver_curious gb_oliver_confident gb_oliver_cheerful gb_oliver_angry gb_jane_shameful
        gb_jane_sad gb_jane_neutral gb_jane_jealousy gb_jane_frustrated gb_jane_curious
        gb_jane_confident voice_479 voice_3143 voice_481 voice_483 voice_592 voice_3137
        voice_589 voice_3141 fr_marie_sad fr_marie_neutral fr_marie_happy fr_marie_excited
        fr_marie_curious fr_marie_angry
        voice_3153 voice_3139 voice_3146 voice_482 voice_3133 voice_3136 voice_3135
        voice_3145 voice_3134 voice_3154 voice_480 voice_3155 voice_3132 voice_3138
        voice_3140 voice_3144 voice_3142
        """.split(),
    "elevenlabs/eleven-v4": """
        adam alice bella bill brian callum charlie chris daniel eric george harry jessica laura liam lily
        matilda river roger sarah will
        """.split(),
}


def _select(label, values, default=None):
    return dict(label=label, values=list(values), default=default)


VOXTRAL_DIRECT = 'voxtral-mini-tts-3-1'
VOXTRAL_OPENROUTER = 'mistralai/voxtral-mini-tts-3-1'
VOXTRAL_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}')


def voxtral_voice(value):
    """Validate a preset slug or an opaque saved-Mistral-voice ID."""
    if not isinstance(value, str):
        raise ValueError('Invalid Mistral voice ID')
    value = value.strip()
    if not value or len(value) > 200 or not value.isprintable() or not VOXTRAL_ID.fullmatch(value):
        raise ValueError('Invalid Mistral voice ID')
    return value


def controls(spec):
    """Return public fields only. None means omit the parameter (provider default)."""
    fields = {}
    key = spec.id
    if spec.output == 'speech' and key in VOICES:
        fields['voice'] = _select('Voice', VOICES[key], VOICES[key][0])
        if key == VOXTRAL_OPENROUTER:
            fields['custom_voice_id'] = dict(label='Saved Mistral voice ID (optional; overrides preset)', maxLength=200, default='', input='text')
        if key not in ('elevenlabs/eleven-v4', VOXTRAL_OPENROUTER):
            fields['speed'] = _select('Speed', [0.5, 0.75, 0.9, 1, 1.1, 1.25, 1.5, 1.75, 2], 1)
            fields['instructions'] = dict(label='Delivery instructions', maxLength=400, default='')
    elif spec.output == 'speech' and spec.id == VOXTRAL_DIRECT:
        fields['voice_id'] = dict(label='Mistral voice ID (preset or saved custom voice)', maxLength=200, default='', input='text')
    elif spec.output == 'image':
        if key == 'gpt-image-2':
            fields['size'] = _select('Size', ['1024x1024', '1536x1024', '1024x1536', 'auto'])
        elif spec.provider == 'openrouter':
            fields['aspect_ratio'] = _select('Aspect ratio', ['1:1', '3:2', '2:3', '4:3', '3:4', '16:9', '9:16'])
        if key in ('gpt-image-2', 'openai/gpt-image-2', 'openai/gpt-image-2.6-flare'):
            fields['quality'] = _select('Quality', ['low', 'medium', 'high'])
        elif key in ('google/gemini-nano-banana-3', 'meta/muse-image-2', 'qwen/qwen-image-3-pro',
                     'black-forest-labs/flux-3-1-image'):
            sizes = ['1K', '2K'] if key == 'qwen/qwen-image-3-pro' else ['1K', '2K', '4K']
            fields['resolution'] = _select('Resolution', sizes)
            if key == 'black-forest-labs/flux-3-1-image':
                fields['quality'] = _select('Quality', ['low', 'high'])
    elif spec.output == 'video':
        veo = key == 'google/veo-3.1-lite'
        durations = [4, 6, 8] if veo else [4, 5, 6, 8, 10, 15]
        fields['duration'] = _select('Duration (seconds)', durations)
        fields['aspect_ratio'] = _select('Aspect ratio', ['16:9', '9:16'] if veo else ['16:9', '9:16', '1:1', '4:3', '3:4'])
        if key not in ('meta/muse-video-2', 'google/veo-3.1-lite'):
            fields['resolution'] = _select('Resolution', ['720p', '1080p'])
    elif key == 'music_v1' and spec.output == 'music':
        fields['music_length_ms'] = _select('Duration', [10000, 15000, 30000, 60000, 90000, 120000])
        fields['force_instrumental'] = _select('Instrumental only', [False, True])
    for name, field in fields.items():
        default = spec.extra_body.get(name)
        if default in field.get('values', []):
            field['default'] = default
    return fields


def with_options(spec, options):
    """Never pass through arbitrary request fields or mutate catalog defaults."""
    if not isinstance(options, dict):
        raise ValueError('Expected a media options object')
    fields = controls(spec) if spec else {}
    if options.keys() - fields.keys():
        raise ValueError('Unsupported option for this model')
    for name, value in options.items():
        field = fields[name]
        if 'values' in field:
            valid = any(value == v and isinstance(value, bool) == isinstance(v, bool) for v in field['values'])
        else:
            valid = isinstance(value, str) and len(value) <= field['maxLength']
        if not valid:
            raise ValueError('Invalid ' + field['label'])
    if not options:
        return spec
    values = dict(spec.extra_body)
    if spec and spec.id in (VOXTRAL_DIRECT, VOXTRAL_OPENROUTER):
        custom_name = 'voice_id' if spec.id == VOXTRAL_DIRECT else 'custom_voice_id'
        custom = options.get(custom_name, '')
        if not isinstance(custom, str):
            raise ValueError('Invalid Mistral voice ID')
        custom = custom.strip()
        if spec.id == VOXTRAL_OPENROUTER:
            preset = options.get('voice', spec.extra_body.get('voice', ''))
            if not isinstance(preset, str):
                raise ValueError('Invalid Mistral voice ID')
            values['voice'] = voxtral_voice(custom or preset.strip())
            values.pop('custom_voice_id', None)
        elif custom:
            values['voice_id'] = voxtral_voice(custom)
        else:
            values.pop('voice_id', None)
        values.update({k: v for k, v in options.items()
                       if k not in (custom_name, 'custom_voice_id', 'voice', 'voice_id')})
    else:
        values.update(options)
    return replace(spec, extra_body=values)
