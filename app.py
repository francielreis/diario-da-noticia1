from jinja2 import DictLoader
from flask import Response, Flask, render_template, request, redirect, url_for, session, abort, jsonify
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import or_
from sqlalchemy.engine import make_url
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from functools import wraps
from urllib.parse import urlparse
import cloudinary
import cloudinary.uploader
import hmac
import os
import secrets
import json
import time
from threading import Lock
from urllib.request import Request, urlopen

app = Flask(__name__)

secret_key = os.environ.get('SECRET_KEY')

if not secret_key:
    if os.environ.get('RENDER'):
        raise RuntimeError('Configure a variável SECRET_KEY no Render.')
    secret_key = 'somente-desenvolvimento-local'

app.secret_key = secret_key

app.config.update(
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    MAX_CONTENT_LENGTH=10 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=bool(os.environ.get('RENDER')),
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8)
)

cloudinary.config(
    cloud_name=os.environ.get('CLOUDINARY_CLOUD_NAME'),
    api_key=os.environ.get('CLOUDINARY_API_KEY'),
    api_secret=os.environ.get('CLOUDINARY_API_SECRET'),
    secure=True
)

database_url = os.environ.get('DATABASE_URL')

if database_url:
    if database_url.startswith('postgres://'):
        database_url = database_url.replace(
            'postgres://', 'postgresql+psycopg://', 1
        )
    elif database_url.startswith('postgresql://'):
        database_url = database_url.replace(
            'postgresql://', 'postgresql+psycopg://', 1
        )

# Permite atualizar somente o host do Postgres, sem expor nem substituir
# a senha existente em DATABASE_URL. Remova o override quando nao precisar.
database_host_override = os.environ.get('DATABASE_HOST_OVERRIDE', '').strip()
if database_url and database_host_override:
    database_url = make_url(database_url).set(host=database_host_override)

app.config['SQLALCHEMY_DATABASE_URI'] = (
    database_url or 'sqlite:///diario.db'
)

db = SQLAlchemy(app)

CATEGORIAS = [
    'Piauí', 'Política', 'Brasil', 'Economia', 'Cidades',
    'Esportes', 'Educação', 'Saúde', 'Polícia', 'Tecnologia'
]

EXTENSOES_PERMITIDAS = {'png', 'jpg', 'jpeg', 'webp'}


def arquivo_permitido(nome_arquivo):
    if not nome_arquivo or '.' not in nome_arquivo:
        return False

    extensao = nome_arquivo.rsplit('.', 1)[1].lower()
    return extensao in EXTENSOES_PERMITIDAS


def salvar_imagem(arquivo):
    if not arquivo or not arquivo.filename:
        return ''

    if not arquivo_permitido(arquivo.filename):
        raise ValueError(
            'Formato não permitido. Use JPG, JPEG, PNG ou WEBP.'
        )

    configuracoes = {
        'CLOUDINARY_CLOUD_NAME': os.environ.get('CLOUDINARY_CLOUD_NAME'),
        'CLOUDINARY_API_KEY': os.environ.get('CLOUDINARY_API_KEY'),
        'CLOUDINARY_API_SECRET': os.environ.get('CLOUDINARY_API_SECRET')
    }

    faltando = [
        nome for nome, valor in configuracoes.items() if not valor
    ]

    if faltando:
        raise RuntimeError(
            'Cloudinary não configurado. Faltam: ' + ', '.join(faltando)
        )

    resultado = cloudinary.uploader.upload(
        arquivo,
        folder='diario-da-noticia',
        resource_type='image'
    )

    url = resultado.get('secure_url')

    if not url:
        raise RuntimeError(
            'O Cloudinary não retornou o endereço da imagem.'
        )

    return url


def obter_public_id(caminho_imagem):
    if not caminho_imagem:
        return None

    if 'res.cloudinary.com' not in caminho_imagem:
        return None

    try:
        partes = caminho_imagem.split('/upload/', 1)

        if len(partes) != 2:
            return None

        partes_caminho = partes[1].split('/')
        indice_versao = None

        for i, parte in enumerate(partes_caminho):
            if parte.startswith('v') and parte[1:].isdigit():
                indice_versao = i
                break

        if indice_versao is not None:
            partes_caminho = partes_caminho[indice_versao + 1:]

        caminho = '/'.join(partes_caminho)
        public_id = os.path.splitext(caminho)[0]

        return public_id or None

    except Exception:
        return None


def apagar_imagem(caminho_imagem):
    public_id = obter_public_id(caminho_imagem)

    if not public_id:
        return

    try:
        cloudinary.uploader.destroy(
            public_id,
            resource_type='image'
        )
    except Exception as erro:
        app.logger.warning(
            'Não foi possível apagar imagem do Cloudinary: %r',
            erro
        )


def link_http_valido(link):
    if not link:
        return True

    try:
        parsed = urlparse(link)
        return (
            parsed.scheme in {'http', 'https'}
            and bool(parsed.netloc)
        )
    except Exception:
        return False


def csrf_token():
    token = session.get('_csrf_token')

    if not token:
        token = secrets.token_urlsafe(32)
        session['_csrf_token'] = token

    return token


app.jinja_env.globals['csrf_token'] = csrf_token


def csrf_valido():
    esperado = session.get('_csrf_token', '')
    recebido = request.form.get('_csrf_token', '')

    return bool(
        esperado
        and recebido
        and hmac.compare_digest(esperado, recebido)
    )


def exigir_csrf():
    if request.method == 'POST' and not csrf_valido():
        abort(
            400,
            description=(
                'Formulário expirado ou inválido. '
                'Atualize a página e tente novamente.'
            )
        )


def admin_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if not session.get('admin'):
            return redirect(url_for('admin'))

        return func(*args, **kwargs)

    return wrapper


class Noticia(db.Model):
    __tablename__ = 'noticias'

    id = db.Column(db.Integer, primary_key=True)
    categoria = db.Column(db.String(100), nullable=False)
    titulo = db.Column(db.String(250), nullable=False)
    resumo = db.Column(db.Text, nullable=True)
    conteudo = db.Column(db.Text, nullable=True)
    imagem = db.Column(db.Text, nullable=True)
    data_publicacao = db.Column(
        db.DateTime,
        default=datetime.utcnow,
        index=True
    )


class Patrocinador(db.Model):
    __tablename__ = 'patrocinadores'

    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(200), nullable=False)
    imagem = db.Column(db.Text, nullable=True)
    link = db.Column(db.Text, nullable=True)
    ativo = db.Column(db.Boolean, default=True)


with app.app_context():
    db.create_all()


@app.template_filter('data_br')
def data_br(valor):
    if not valor:
        return ''

    if valor.tzinfo is None:
        valor = valor.replace(tzinfo=timezone.utc)

    local = valor.astimezone(ZoneInfo('America/Fortaleza'))
    return local.strftime('%d/%m/%Y às %H:%M')


@app.context_processor
def contexto_portal():
    if request.endpoint not in {'inicio', 'noticia'}:
        return {}

    agora = datetime.now(ZoneInfo('America/Fortaleza'))

    meses = (
        'janeiro', 'fevereiro', 'março', 'abril', 'maio', 'junho',
        'julho', 'agosto', 'setembro', 'outubro', 'novembro', 'dezembro'
    )

    patrocinadores = db.session.scalars(
        db.select(Patrocinador)
        .where(Patrocinador.ativo.is_(True))
        .order_by(Patrocinador.id.desc())
    ).all()

    return {
        'categorias': CATEGORIAS,
        'patrocinadores': patrocinadores,
        'ultimas_assistente': [n.titulo for n in db.session.scalars(db.select(Noticia).order_by(Noticia.data_publicacao.desc(), Noticia.id.desc()).limit(3)).all()],
        'hoje_portal': (
            f'{agora.day} de {meses[agora.month - 1]} de {agora.year}'
        ),
        'ano_portal': agora.year,
        'instagram_url': 'https://www.instagram.com/diari_odanoticia/'
    }


def noticias_recentes(limite=5, categoria=None, excluir=None):
    stmt = db.select(Noticia)

    if categoria:
        stmt = stmt.where(Noticia.categoria == categoria)

    if excluir is not None:
        stmt = stmt.where(Noticia.id != excluir)

    return db.session.scalars(
        stmt.order_by(
            Noticia.data_publicacao.desc(),
            Noticia.id.desc()
        ).limit(limite)
    ).all()


@app.route('/')
def inicio():
    page = max(request.args.get('page', 1, type=int) or 1, 1)
    categoria = request.args.get('categoria', '').strip()

    if categoria not in CATEGORIAS:
        categoria = ''

    busca = request.args.get('q', '').strip()[:200]
    stmt = db.select(Noticia)

    if categoria:
        stmt = stmt.where(Noticia.categoria == categoria)

    if busca:
        termo = f'%{busca}%'
        stmt = stmt.where(
            or_(
                Noticia.titulo.ilike(termo),
                Noticia.resumo.ilike(termo),
                Noticia.conteudo.ilike(termo)
            )
        )

    paginacao = db.paginate(
        stmt.order_by(
            Noticia.data_publicacao.desc(),
            Noticia.id.desc()
        ),
        page=page,
        per_page=15,
        error_out=False
    )

    secoes = []

    if page == 1 and not categoria and not busca:
        for cat in CATEGORIAS:
            items = noticias_recentes(4, categoria=cat)

            if items:
                secoes.append({
                    'nome': cat,
                    'noticias': items
                })

    return render_template(
        'index.html',
        noticias=paginacao.items,
        paginacao=paginacao,
        categoria_atual=categoria,
        busca=busca,
        secoes=secoes,
        ultimas=noticias_recentes()
    )


@app.route('/noticia/<int:id>')
def noticia(id):
    item = db.get_or_404(Noticia, id)

    return render_template(
        'noticia.html',
        noticia=item,
        categoria_atual=item.categoria,
        relacionadas=noticias_recentes(3, item.categoria, id),
        ultimas=noticias_recentes(5, excluir=id)
    )


@app.route('/admin', methods=['GET', 'POST'])
def admin():
    erro = None

    if request.method == 'POST':
        exigir_csrf()

        usuario = request.form.get('usuario', '').strip()
        senha = request.form.get('senha', '')

        admin_usuario = os.environ.get('ADMIN_USER', '').strip()
        admin_senha = os.environ.get('ADMIN_PASSWORD', '')

        if not admin_usuario or not admin_senha:
            erro = (
                'Painel ainda não configurado. '
                'Defina ADMIN_USER e ADMIN_PASSWORD no Render.'
            )

        elif (
            hmac.compare_digest(usuario, admin_usuario)
            and hmac.compare_digest(senha, admin_senha)
        ):
            session.clear()
            session['admin'] = True
            session.permanent = True
            csrf_token()

            return redirect(url_for('painel'))

        else:
            erro = 'Usuário ou senha incorretos.'

    return render_template('login.html', erro=erro)


@app.route('/admin/painel')
@admin_required
def painel():
    noticias = db.session.scalars(
        db.select(Noticia)
        .order_by(Noticia.data_publicacao.desc())
    ).all()

    patrocinadores = db.session.scalars(
        db.select(Patrocinador)
        .order_by(Patrocinador.id.desc())
    ).all()

    return render_template(
        'painel.html',
        noticias=noticias,
        patrocinadores=patrocinadores
    )


@app.route('/admin/nova-noticia', methods=['GET', 'POST'])
@admin_required
def nova_noticia():
    erro = None

    if request.method == 'POST':
        exigir_csrf()

        categoria = request.form.get('categoria', '').strip()
        titulo = request.form.get('titulo', '').strip()
        resumo = request.form.get('resumo', '').strip()
        conteudo = request.form.get('conteudo', '').strip()

        if categoria not in CATEGORIAS:
            erro = 'Selecione uma categoria válida.'
        elif not titulo:
            erro = 'Informe o título.'
        elif not resumo:
            erro = 'Informe o resumo.'
        elif not conteudo:
            erro = 'Informe o conteúdo da notícia.'

        if erro:
            return render_template(
                'nova_noticia.html',
                erro=erro,
                categorias=CATEGORIAS
            )

        arquivo = request.files.get('imagem')

        try:
            imagem = salvar_imagem(arquivo)
        except Exception as erro_upload:
            return render_template(
                'nova_noticia.html',
                erro='Erro ao enviar a imagem: ' + str(erro_upload),
                categorias=CATEGORIAS
            )

        nova = Noticia(
            categoria=categoria,
            titulo=titulo,
            resumo=resumo,
            conteudo=conteudo,
            imagem=imagem
        )

        try:
            db.session.add(nova)
            db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.exception('Erro ao salvar notícia.')

            return render_template(
                'nova_noticia.html',
                erro='Não foi possível salvar a notícia. Tente novamente.',
                categorias=CATEGORIAS
            )

        return redirect(url_for('noticia', id=nova.id))

    return render_template(
        'nova_noticia.html',
        erro=erro,
        categorias=CATEGORIAS
    )


@app.route('/admin/editar-noticia/<int:id>', methods=['GET', 'POST'])
@admin_required
def editar_noticia(id):
    noticia = db.get_or_404(Noticia, id)
    erro = None

    if request.method == 'POST':
        exigir_csrf()

        categoria = request.form.get('categoria', '').strip()
        titulo = request.form.get('titulo', '').strip()
        resumo = request.form.get('resumo', '').strip()
        conteudo = request.form.get('conteudo', '').strip()

        if categoria not in CATEGORIAS:
            erro = 'Selecione uma categoria válida.'
        elif not titulo:
            erro = 'Informe o título.'
        elif not resumo:
            erro = 'Informe o resumo.'
        elif not conteudo:
            erro = 'Informe o conteúdo da notícia.'

        if erro:
            return render_template(
                'editar_noticia.html',
                noticia=noticia,
                erro=erro,
                categorias=CATEGORIAS
            )

        imagem_antiga = noticia.imagem
        arquivo = request.files.get('imagem')
        nova_imagem = None

        if arquivo and arquivo.filename:
            try:
                nova_imagem = salvar_imagem(arquivo)
            except Exception as erro_upload:
                return render_template(
                    'editar_noticia.html',
                    noticia=noticia,
                    erro='Erro ao enviar a imagem: ' + str(erro_upload),
                    categorias=CATEGORIAS
                )

        noticia.categoria = categoria
        noticia.titulo = titulo
        noticia.resumo = resumo
        noticia.conteudo = conteudo

        if nova_imagem:
            noticia.imagem = nova_imagem

        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.exception('Erro ao editar notícia.')

            return render_template(
                'editar_noticia.html',
                noticia=noticia,
                erro='Não foi possível salvar as alterações.',
                categorias=CATEGORIAS
            )

        if (
            nova_imagem
            and imagem_antiga
            and imagem_antiga != nova_imagem
        ):
            apagar_imagem(imagem_antiga)

        return redirect(url_for('noticia', id=noticia.id))

    return render_template(
        'editar_noticia.html',
        noticia=noticia,
        erro=erro,
        categorias=CATEGORIAS
    )


@app.route('/admin/excluir-noticia/<int:id>', methods=['POST'])
@admin_required
def excluir_noticia(id):
    exigir_csrf()

    noticia = db.get_or_404(Noticia, id)
    imagem = noticia.imagem

    try:
        db.session.delete(noticia)
        db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception('Erro ao excluir notícia.')
        abort(500)

    apagar_imagem(imagem)
    return redirect(url_for('painel'))


@app.route('/admin/novo-patrocinador', methods=['GET', 'POST'])
@admin_required
def novo_patrocinador():
    erro = None

    if request.method == 'POST':
        exigir_csrf()

        nome = request.form.get('nome', '').strip()
        link = request.form.get('link', '').strip()
        arquivo = request.files.get('imagem')

        if not nome:
            erro = 'Informe o nome do patrocinador.'
        elif not link_http_valido(link):
            erro = 'O link deve começar com http:// ou https://.'
        elif not arquivo or not arquivo.filename:
            erro = 'Selecione uma imagem para o patrocinador.'

        if erro:
            return render_template(
                'novo_patrocinador.html',
                erro=erro
            )

        try:
            imagem = salvar_imagem(arquivo)
        except Exception as erro_upload:
            return render_template(
                'novo_patrocinador.html',
                erro='Erro ao enviar a imagem: ' + str(erro_upload)
            )

        patrocinador = Patrocinador(
            nome=nome,
            imagem=imagem,
            link=link,
            ativo=True
        )

        try:
            db.session.add(patrocinador)
            db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.exception('Erro ao salvar patrocinador.')

            return render_template(
                'novo_patrocinador.html',
                erro='Não foi possível cadastrar o patrocinador.'
            )

        return redirect(url_for('painel'))

    return render_template('novo_patrocinador.html', erro=erro)


@app.route('/admin/editar-patrocinador/<int:id>', methods=['GET', 'POST'])
@admin_required
def editar_patrocinador(id):
    patrocinador = db.get_or_404(Patrocinador, id)
    erro = None

    if request.method == 'POST':
        exigir_csrf()
        nome = request.form.get('nome', '').strip()
        link = request.form.get('link', '').strip()
        if not nome:
            erro = 'Informe o nome do patrocinador.'
        elif not link_http_valido(link):
            erro = 'O link deve começar com http:// ou https://.'
        else:
            patrocinador.nome = nome
            patrocinador.link = link or None
            try:
                db.session.commit()
                return redirect(url_for('painel'))
            except Exception:
                db.session.rollback()
                app.logger.exception('Falha ao editar patrocinador.')
                erro = 'Não foi possível salvar o patrocinador.'

    return render_template(
        'editar_patrocinador.html', patrocinador=patrocinador, erro=erro
    )


@app.route('/admin/patrocinador/<int:id>/alternar', methods=['POST'])
@admin_required
def alternar_patrocinador(id):
    exigir_csrf()

    patrocinador = db.get_or_404(Patrocinador, id)
    patrocinador.ativo = not patrocinador.ativo

    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        abort(500)

    return redirect(url_for('painel'))


@app.route('/admin/excluir-patrocinador/<int:id>', methods=['POST'])
@admin_required
def excluir_patrocinador(id):
    exigir_csrf()

    patrocinador = db.get_or_404(Patrocinador, id)
    imagem = patrocinador.imagem

    try:
        db.session.delete(patrocinador)
        db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception('Erro ao excluir patrocinador.')
        abort(500)

    apagar_imagem(imagem)
    return redirect(url_for('painel'))


@app.route('/admin/sair')
def sair():
    session.clear()
    return redirect(url_for('admin'))


@app.errorhandler(400)
def erro_400(error):
    return (
        '<h1>Solicitação inválida</h1><p>'
        + getattr(error, 'description', '')
        + "</p><p><a href='javascript:history.back()'>Voltar</a></p>",
        400
    )


@app.errorhandler(404)
def erro_404(error):
    return (
        "<h1>Página não encontrada</h1>"
        "<p><a href='/'>Voltar para o Diário da Notícia</a></p>",
        404
    )


@app.errorhandler(413)
def arquivo_grande(error):
    return (
        "<h1>Imagem muito grande</h1>"
        "<p>Envie uma imagem com até 10 MB.</p>"
        "<p><a href='javascript:history.back()'>Voltar</a></p>",
        413
    )


@app.errorhandler(500)
def erro_500(error):
    db.session.rollback()

    return (
        "<h1>Erro interno</h1>"
        "<p>Não foi possível concluir a operação. Tente novamente.</p>"
        "<p><a href='/'>Voltar para o portal</a></p>",
        500
    )



# Dados meteorológicos de Picos (PI) – MET Norway, CC BY 4.0.
_clima_cache = {}
_CIDADES_CLIMA = {
    'Picos': (-7.0769, -41.4669),
    'Campo Grande do Piauí': (-7.129, -41.035),
    'Monsenhor Hipólito': (-6.992, -41.031),
}
_clima_lock = Lock()


@app.route('/api/tempo')
def api_tempo():
    cidade = request.args.get('cidade', 'Picos')
    if cidade not in _CIDADES_CLIMA:
        return jsonify({'erro': 'Cidade não atendida'}), 400
    lat, lon = _CIDADES_CLIMA[cidade]
    with _clima_lock:
        cached = _clima_cache.get(cidade)
        if cached and time.monotonic() < cached['expira_em']:
            return jsonify(cached['dados'])
        request_clima = Request(
            'https://api.met.no/weatherapi/locationforecast/2.0/compact'
            f'?lat={lat}&lon={lon}',
            headers={
                'User-Agent': 'DiarioDaNoticia/1.0 (https://github.com/francielreis/diario-da-noticia1)',
                'Accept': 'application/json'
            }
        )
        try:
            with urlopen(request_clima, timeout=6) as resposta:
                previsao = json.load(resposta)
            periodo = previsao['properties']['timeseries'][0]
            dados_tempo = periodo['data']
            proximas = dados_tempo.get('next_1_hours') or dados_tempo.get('next_6_hours') or {}
            temperatura = float(dados_tempo['instant']['details']['air_temperature'])
            # Agrupa a previsão horária no fuso local do Piauí.
            # Min./máx. de hoje são calculadas a partir dos horários
            # ainda disponíveis na previsão, sem inventar dados passados.
            dias = {}
            for item in previsao['properties'].get('timeseries', []):
                local = datetime.fromisoformat(
                    item['time'].replace('Z', '+00:00')
                ).astimezone(ZoneInfo('America/Fortaleza'))
                data_local = local.date()
                detalhes = item['data'].get('instant', {}).get('details', {})
                temp_hora = detalhes.get('air_temperature')
                if temp_hora is None:
                    continue
                simbolo = (
                    item['data'].get('next_1_hours')
                    or item['data'].get('next_6_hours')
                    or item['data'].get('next_12_hours')
                    or {}
                ).get('summary', {}).get('symbol_code', '')
                dia = dias.setdefault(data_local, {
                    'temperaturas': [], 'condicao': '', 'hora_simbolo': 99
                })
                dia['temperaturas'].append(float(temp_hora))
                distancia_meio_dia = abs(local.hour - 12)
                if simbolo and distancia_meio_dia < dia['hora_simbolo']:
                    dia['condicao'] = simbolo
                    dia['hora_simbolo'] = distancia_meio_dia

            hoje_local = datetime.now(ZoneInfo('America/Fortaleza')).date()
            semana = ('Seg', 'Ter', 'Qua', 'Qui', 'Sex', 'Sáb', 'Dom')
            previsao_dias = []
            for data_local, valores in sorted(dias.items()):
                if data_local < hoje_local:
                    continue
                deslocamento = (data_local - hoje_local).days
                if deslocamento > 2:
                    break
                temperaturas = valores['temperaturas']
                previsao_dias.append({
                    'dia': 'Hoje' if deslocamento == 0 else (
                        'Amanhã' if deslocamento == 1 else semana[data_local.weekday()]
                    ),
                    'data': data_local.strftime('%d/%m'),
                    'min': round(min(temperaturas)),
                    'max': round(max(temperaturas)),
                    'condicao': valores['condicao']
                })

            clima = {
                'cidade': cidade + ', PI',
                'temperatura': round(temperatura),
                'condicao': proximas.get('summary', {}).get('symbol_code', ''),
                'previsto_para': periodo.get('time'),
                'previsao': previsao_dias
            }
            _clima_cache[cidade] = {'dados': clima, 'expira_em': time.monotonic() + 1200}
            return jsonify(clima)
        except (OSError, ValueError, KeyError, IndexError, TypeError) as erro:
            app.logger.warning('Clima indisponível: %s', erro)
            if cached:
                return jsonify(cached['dados'])
            return jsonify({'erro': 'Temperatura indisponível'}), 503


# Visual e páginas incluídos neste arquivo.

PORTAL_CSS = r"""
.instagram-icon{display:inline-block;vertical-align:middle;flex-shrink:0;margin-right:5px}
:root{--red:#ba1828;--ink:#17191c;--muted:#687078;--line:#e4e6e9;--paper:#fff;--soft:#f5f6f8}*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font-family:Arial,Helvetica,sans-serif}a{color:inherit;text-decoration:none}button,input{font:inherit}button{cursor:pointer}img{display:block;max-width:100%}[hidden]{display:none!important}h1,h2,h3,p{margin-top:0}a:focus-visible,button:focus-visible,input:focus-visible{outline:3px solid #de9b24;outline-offset:4px}.wrap{width:min(1180px,calc(100% - 48px));margin:auto}.sr-only,.skip:not(:focus){position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}.skip:focus{display:block;padding:15px;background:white}.topline{border-bottom:1px solid var(--line);font-size:11px;color:#646970}.topline .wrap{display:flex;justify-content:space-between;gap:20px;padding:11px 0}.topline a{color:var(--ink)}.masthead{display:grid;grid-template-columns:320px 1fr 225px;align-items:center;gap:40px;padding:34px 0}.brand{display:inline-flex;flex-direction:column;line-height:.88;color:var(--ink)}.brand-over{font-weight:800;letter-spacing:4px;font-size:17px;line-height:1.5}.brand strong{font-weight:900;letter-spacing:-3px;font-size:53px}.brand-dot{color:var(--red)}.brand-tag{font-size:9px;letter-spacing:1.4px;margin-top:12px;color:var(--muted)}.search{display:flex;height:44px;border:1px solid var(--line);background:var(--soft);border-radius:3px;overflow:hidden}.search input{width:100%;min-width:0;padding:12px;border:0;background:transparent;font-size:13px}.search button{border:0;background:var(--red);color:white;padding:0 18px;font-size:12px;font-weight:bold}.redacao{font-size:10px;letter-spacing:1px;color:var(--muted)}.redacao strong{display:block;margin:8px 0;font-size:15px;letter-spacing:0;color:var(--ink)}.redacao a{font-size:11px;letter-spacing:0}.live-dot{display:inline-block;width:6px;height:6px;background:var(--red);border-radius:50%;margin-right:4px}.nav{background:var(--ink);border-top:3px solid var(--red)}.nav-inner{display:flex;overflow-x:auto;scrollbar-width:thin;gap:0}.nav a{flex-shrink:0;color:white;padding:17px 15px;font-size:12px;font-weight:700;border-bottom:3px solid transparent}.nav a:first-child{padding-left:0;padding-right:24px}.nav a.active,.nav a:hover{color:#ffb7be;border-bottom-color:var(--red)}.ad-top{max-width:1000px;margin:25px auto 30px}.ad-label{display:block;text-align:center;text-transform:uppercase;font-size:9px;letter-spacing:1.4px;color:#878c93;margin-bottom:8px}.ad img{width:100%;height:130px;object-fit:contain;background:var(--soft)}.ad-name{background:var(--soft);padding:30px;text-align:center;font-weight:bold}.ad-controls{display:flex;gap:10px;align-items:center;justify-content:center;margin-top:8px;color:var(--muted);font-size:10px}.ad-controls button{border:1px solid var(--line);background:white;padding:3px 10px}.section-heading{display:flex;align-items:center;justify-content:space-between;gap:20px;border-top:3px solid var(--ink);border-bottom:1px solid var(--line);padding:14px 0;margin:34px 0 22px}.section-heading h2{font-size:24px;letter-spacing:-.7px;margin:0}.section-heading a{font-size:11px;font-weight:bold;color:var(--red);white-space:nowrap}.editorial{font-size:10px;font-weight:bold;text-transform:uppercase;letter-spacing:1.7px;color:var(--red);margin:27px 0 14px}.headline{text-align:center;max-width:990px;margin:25px auto 32px}.eyebrow{font-size:10px;font-weight:800;letter-spacing:1.3px;text-transform:uppercase;color:var(--red);display:block;margin-bottom:9px}.headline .eyebrow{display:flex;align-items:center;justify-content:center;gap:15px}.headline .eyebrow:before,.headline .eyebrow:after{content:'';width:90px;height:1px;background:var(--red)}.headline h1{font:700 clamp(30px,4.3vw,55px)/1.06 Georgia,'Times New Roman',serif;letter-spacing:-1.5px;margin:13px 0 15px}.headline h1 a:hover,.news-card h3:hover,.lead-story h2:hover{color:var(--red)}.headline p{font-size:15px;line-height:1.65;color:var(--muted);max-width:820px;margin:0 auto 12px}time{font-size:10px;line-height:1.6;color:var(--muted)}.hero-grid{display:grid;grid-template-columns:1.85fr 1fr 1fr;gap:24px;padding-bottom:26px;border-bottom:1px solid var(--line)}.hero-photo .news-photo{aspect-ratio:1.5}.hero-photo .news-photo img{width:100%;height:100%;object-fit:cover}.hero-photo-caption{padding:10px 0;font-size:10px;color:var(--muted)}.hero-list{border-left:1px solid var(--line);padding-left:22px;display:flex;flex-direction:column;gap:19px}.hero-list article{padding-bottom:16px;border-bottom:1px solid var(--line)}.hero-list h2{font-size:17px;line-height:1.3;margin:0 0 7px;letter-spacing:-.3px}.hero-secondary .news-photo{aspect-ratio:1.4}.hero-secondary h2{font:700 25px/1.15 Georgia,serif;margin:12px 0}.news-photo{background:var(--soft);overflow:hidden;aspect-ratio:1.6}.news-photo img{width:100%;height:100%;object-fit:cover}.photo-placeholder{height:100%;min-height:100px;display:flex;flex-direction:column;justify-content:center;align-items:center;background:linear-gradient(140deg,#24272d,#424750);color:#fff}.photo-placeholder span{font-size:10px;letter-spacing:3px}.photo-placeholder strong{font-size:26px;letter-spacing:-1px}.content-columns{display:grid;grid-template-columns:minmax(0,1fr) 285px;gap:35px}.news-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:24px}.card-body{padding:13px 0}.news-card h3{font-size:18px;line-height:1.3;letter-spacing:-.35px;margin:0 0 10px}.news-card p{font-size:13px;color:var(--muted);line-height:1.6;margin:10px 0 0}.news-card.compact>a{display:grid;grid-template-columns:95px 1fr;gap:14px}.compact .news-photo{height:82px;aspect-ratio:auto}.compact .card-body{padding:0}.compact h3{font-size:14px}.compact .eyebrow{font-size:9px;margin-bottom:5px}.side-title{border-top:3px solid var(--red);font-size:17px;padding-top:14px;margin:34px 0 20px}.sidebar .ad{margin:24px 0}.ad-side img{height:auto;max-height:340px;object-fit:contain}.latest-list{display:grid;gap:18px}.latest-list article{border-bottom:1px solid var(--line);padding-bottom:17px}.newsletter{background:var(--soft);border-top:3px solid var(--red);padding:22px;margin-top:30px}.newsletter h3{font:700 25px/1.1 Georgia,serif}.newsletter p{font-size:13px;line-height:1.7;color:var(--muted)}.newsletter a{display:block;background:var(--ink);color:white;font-size:12px;font-weight:bold;text-align:center;padding:13px}.section-grid{display:grid;grid-template-columns:1.05fr 1fr;gap:25px}.lead-story .news-photo{aspect-ratio:1.55}.lead-story h2{font:700 26px/1.12 Georgia,serif;margin:12px 0}.section-list{display:flex;flex-direction:column;gap:18px}.inline-ad{margin:30px 0}.filtered-title{font:700 36px/1.1 Georgia,serif;margin:30px 0 8px}.filter-summary{font-size:13px;color:var(--muted);margin-bottom:25px}.clear-filter{color:var(--red);font-weight:bold}.empty{padding:40px 25px;border:1px solid var(--line);background:var(--soft);line-height:1.7}.pagination{display:flex;justify-content:center;gap:6px;flex-wrap:wrap;margin:30px 0}.pagination a,.pagination span{display:block;padding:10px 14px;font-size:12px;border:1px solid var(--line)}.pagination .current{background:var(--ink);color:white}.pagination a:hover{border-color:var(--red);color:var(--red)}.footer{background:#17191c;color:white;margin-top:60px;padding:40px 0 20px}.footer-head{display:flex;justify-content:space-between;align-items:center;gap:30px;border-bottom:1px solid #36393e;padding-bottom:25px;margin-bottom:28px}.brand-footer{color:white}.brand-footer strong{font-size:40px}.brand-footer .brand-over{font-size:12px}.footer-head p{font-size:13px;color:#b8bdc5;line-height:1.7;margin:0}.footer h2{font-size:14px;margin-bottom:18px}.partner-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:16px}.partner{background:white;color:var(--ink);padding:14px;text-align:center;border-radius:3px}.partner img{width:100%;height:100px;object-fit:contain}.partner strong{display:block;font-size:11px;margin-top:8px}.footer-bottom{display:flex;justify-content:space-between;gap:20px;border-top:1px solid #36393e;margin-top:30px;padding-top:20px;font-size:10px;color:#b8bdc5}.breadcrumbs{font-size:11px;color:var(--muted);margin:25px 0}.breadcrumbs a{color:var(--red)}.article-head{max-width:920px;margin-bottom:26px}.article-head h1{font:700 clamp(32px,4.4vw,53px)/1.08 Georgia,serif;letter-spacing:-1px;margin:13px 0 18px}.article-head .summary{font-size:19px;line-height:1.65;color:var(--muted);margin-bottom:22px}.byline{border-top:1px solid var(--line);border-bottom:1px solid var(--line);padding:14px 0;font-size:11px;display:flex;gap:20px;flex-wrap:wrap}.article-image{width:100%;height:auto;max-height:650px;object-fit:contain;background:var(--soft);margin:15px 0 25px}.article-text{font-size:18px;line-height:1.85;white-space:pre-line;overflow-wrap:anywhere;max-width:760px}.article-text a{color:var(--red);font-weight:700;text-decoration:underline;text-underline-offset:3px;overflow-wrap:anywhere}.article-text a:hover,.article-text a:focus{color:#7f1220}.share{border-top:1px solid var(--line);margin:32px 0;padding-top:20px}.share h2{font-size:14px}.share-buttons{display:flex;flex-wrap:wrap;gap:9px}.share-buttons a,.share-buttons button{border:1px solid var(--line);background:white;font-size:12px;font-weight:bold;padding:12px 18px}.share-buttons .whatsapp{background:#167744;color:white;border-color:#167744}.share-status{font-size:12px;color:var(--muted);margin-top:10px}.related-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:20px}h1,h2,h3,.brand{overflow-wrap:break-word}.news-card a:hover h3,.hero-list a:hover,.headline a:hover,.lead-story a:hover h2{color:var(--red)}
@media(min-width:1000px){.nav{position:sticky;top:0;z-index:10}}
@media(max-width:1000px){.masthead{grid-template-columns:280px 1fr;gap:25px}.redacao{display:none}.hero-grid{grid-template-columns:1.5fr 1fr}.hero-secondary{grid-column:1/-1}.content-columns{grid-template-columns:minmax(0,1fr) 240px;gap:25px}.news-grid{grid-template-columns:repeat(2,1fr)}}
@media(max-width:740px){.wrap{width:calc(100% - 32px)}.topline .wrap>span{display:none}.topline{font-size:10px}.masthead{grid-template-columns:1fr;gap:24px;padding:25px 0}.brand{align-self:start}.brand strong{font-size:44px}.brand-over{font-size:14px}.search{height:42px}.nav a{padding:14px 13px;font-size:11px}.ad-top{margin:20px auto}.ad img{height:auto;max-height:170px;min-height:65px;object-fit:contain}.headline{margin:25px auto}.headline h1{letter-spacing:-.6px}.headline p{font-size:14px}.hero-grid{grid-template-columns:1fr;gap:20px}.hero-list{border-left:0;padding:0;display:grid;grid-template-columns:1fr 1fr;gap:14px}.hero-list h2{font-size:15px}.content-columns{display:block}.section-heading h2{font-size:22px}.news-grid{gap:18px}.news-card h3{font-size:16px}.news-card p{font-size:12px}.section-grid{grid-template-columns:1fr}.section-list{display:grid;grid-template-columns:1fr 1fr;gap:18px}.compact>a,.news-card.compact>a{grid-template-columns:1fr;gap:9px}.compact .news-photo{height:100px}.sidebar .latest-list{grid-template-columns:1fr 1fr}.sidebar .ad img{max-height:260px}.partner-grid{grid-template-columns:repeat(2,1fr)}.footer-head{align-items:start;flex-direction:column;gap:20px}.footer-bottom{flex-wrap:wrap}.article-head .summary{font-size:17px}.article-text{font-size:17px;line-height:1.85}.related-grid{grid-template-columns:1fr 1fr}}
@media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}}

/* Clima e publicidade rotativa */
.topline .wrap{align-items:center;flex-wrap:wrap;row-gap:8px}
.weather-widget{display:inline-flex;align-items:center;gap:6px;white-space:nowrap;color:var(--ink);border-left:1px solid var(--line);padding-left:12px}
.weather-widget .weather-icon{font-size:20px}
.weather-widget .weather-temp{font-size:16px;font-weight:800}
.weather-widget .weather-city{font-size:10px;color:var(--muted)}
.ad-top [data-slide],.ad-side-rotation [data-slide]{animation:ad-enter .4s ease both}
.ad-side-rotation{margin-bottom:25px}.ad-side-rotation .ad{margin:0}
.ad-controls button{min-width:33px;min-height:30px;border-radius:4px}
@keyframes ad-enter{from{opacity:.4}to{opacity:1}}
@media(max-width:740px){.topline .wrap{gap:8px;justify-content:space-between}.weather-widget{padding-left:0;border:0}.weather-widget .weather-temp{font-size:15px}.weather-widget .weather-city{font-size:9px}}
@media(prefers-reduced-motion:reduce){.ad-top [data-slide],.ad-side-rotation [data-slide]{animation:none}}


/* Previsão de três dias no topo */
.weather-forecast{background:#f7f8fa;border-bottom:1px solid #e4e6e9;color:#23262d}
.weather-forecast .wrap{padding-top:12px;padding-bottom:12px}
.weather-forecast-heading{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:9px}
.weather-forecast-heading>span{font-size:10px;color:#b7192e;font-weight:850;letter-spacing:1.1px}
.weather-forecast-heading strong{color:#444d58;font-weight:700}
.weather-forecast-heading small{font-size:10px;color:#697483}
.weather-forecast-days{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
.weather-forecast-day{display:flex;align-items:center;justify-content:center;gap:12px;background:#fff;border:1px solid #e4e6ed;border-radius:7px;padding:10px 12px;min-width:0}
.weather-forecast-day .weather-day-icon{font-size:27px;flex-shrink:0;line-height:1}
.weather-forecast-day .weather-day-details{display:flex;flex-direction:column;gap:2px;min-width:0}
.weather-forecast-day .weather-day-title{font-size:12px;font-weight:800;color:#2e343d}
.weather-forecast-day .weather-day-range{font-size:12px;white-space:nowrap;color:#424b56}
.weather-forecast-day .weather-day-range strong{font-size:14px;color:#b7192e}
.weather-forecast-loading{grid-column:1/-1;padding:5px 2px;margin:0;color:#657182;font-size:11px}
@media(max-width:600px){
 .weather-forecast .wrap{padding-top:10px;padding-bottom:11px}
 .weather-forecast-heading{margin-bottom:7px}
 .weather-forecast-heading>span{font-size:9px;letter-spacing:.55px}
 .weather-forecast-heading small{font-size:9px}
 .weather-forecast-days{gap:6px}
 .weather-forecast-day{flex-direction:column;gap:5px;text-align:center;padding:8px 2px 9px;border-radius:6px}
 .weather-forecast-day .weather-day-icon{font-size:23px}
 .weather-forecast-day .weather-day-title{font-size:11px}
 .weather-forecast-day .weather-day-range{font-size:10px}
 .weather-forecast-day .weather-day-range strong{font-size:12px}
}

/* Identificação da empresa responsável pelo desenvolvimento */
.developer-credit-top{background:#17191f;border-bottom:2px solid #ba1828;color:#cbd0d9;padding:8px 16px;text-align:center;font-size:11px;letter-spacing:.18px;line-height:1.5}
.developer-credit-top strong{color:#fff;font-weight:800;letter-spacing:.25px}
.developer-credit-footer{display:flex;justify-content:center;text-align:center;margin-top:21px;padding:17px 8px 3px;border-top:1px solid #353b46;font-size:11px;line-height:1.65;letter-spacing:.2px;color:#abb4c3}
.developer-credit-footer strong{color:#fff;font-weight:800}
@media(max-width:600px){.developer-credit-top{padding:7px 12px;font-size:10px}.developer-credit-footer{font-size:10px;margin-top:19px}}
/* Rodapé editorial profissional - Diário da Notícia */
.footer{background:#15181e;color:#f6f7fa;margin-top:65px;padding:0 0 22px}
.footer-accent{height:4px;background:linear-gradient(90deg,#b7192e 0%,#d7354a 40%,#222834 100%)}
.footer-main{display:grid;grid-template-columns:minmax(0,1.5fr) minmax(135px,.75fr) minmax(180px,1fr);gap:54px;padding:48px 0 42px}
.footer-brand{color:#fff;max-width:100%}
.footer-brand .brand-over{font-size:12px;letter-spacing:4px}
.footer-brand strong{font-size:clamp(31px,3.7vw,46px);letter-spacing:-2.6px;line-height:1.04}
.footer-tagline{margin:23px 0 18px;font-size:13px;line-height:1.85;color:#abb3c0}
.footer-editorial{display:inline-flex;align-items:center;gap:5px;color:#b8bec8;font-size:9px;font-weight:700;letter-spacing:1.7px}
.footer-links,.footer-social{min-width:0}
.footer-links h2,.footer-social h2{font:700 13px/1.3 Arial,Helvetica,sans-serif;letter-spacing:.4px;color:#fff;margin:7px 0 19px}
.footer-links a{display:block;width:fit-content;font-size:13px;color:#bac1cd;padding:3px 0;margin:8px 0;transition:color .2s}
.footer-links a:hover,.footer-bottom a:hover{color:#fff}
.footer-social p{font-size:13px;color:#b6bdc8;line-height:1.7;margin:0 0 18px}
.footer-social-link{display:inline-flex;align-items:center;gap:7px;border:1px solid #515968;background:#20242e;color:#fff;border-radius:6px;padding:12px 14px;font-size:12px;font-weight:700;max-width:100%;overflow-wrap:anywhere}
.footer-social-link .instagram-icon{margin-right:0}
.footer-social-link:hover{border-color:#e34e63;background:#292f3c}
.footer-sponsors{border-top:1px solid #343944;padding:35px 0 40px}
.footer-sponsors-header{display:flex;align-items:flex-end;justify-content:space-between;gap:24px;margin-bottom:24px}
.footer-eyebrow{display:block;color:#ee6274;font-size:10px;font-weight:800;letter-spacing:2px;margin-bottom:10px}
.footer-sponsors h2{font:700 clamp(21px,3vw,29px)/1.2 Georgia,'Times New Roman',serif;letter-spacing:-.4px;color:#fff;margin:0 0 10px}
.footer-title-dot{color:#e12a43}
.footer-sponsors-header p{color:#aeb7c3;font-size:13px;line-height:1.6;margin:0}
.footer-advertise{white-space:nowrap;border:1px solid #d74053;background:#bb1a30;color:#fff;border-radius:5px;padding:12px 15px;font-size:12px;font-weight:800;text-align:center}
.footer-advertise:hover{background:#d72b43}
.footer-sponsor-board{background:#f8f9fc;border:1px solid #e5e8ed;border-radius:12px;padding:16px;box-shadow:0 10px 30px rgba(0,0,0,.18)}
.footer-sponsor-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}
.footer-sponsor-card{background:#fff;border:1px solid #e1e4ea;border-radius:8px;overflow:hidden;min-width:0;color:#1d2330;transition:transform .2s,box-shadow .2s}
.footer-sponsor-card:hover{transform:translateY(-3px);box-shadow:0 12px 24px rgba(0,0,0,.19)}
.footer-sponsor-content{display:block;flex:1;color:inherit}
.footer-sponsor-card{display:flex;flex-direction:column}
.footer-sponsor-linkbox{display:flex;flex-direction:column;gap:9px;padding:12px 10px;border-top:1px solid #e8ebf0}
.footer-sponsor-url{font-size:11px;color:#4c617c;overflow-wrap:anywhere;text-decoration:underline}
.footer-sponsor-visit{display:block;background:#bd1d32;border-radius:5px;color:#fff;font-size:11px;font-weight:800;padding:10px 6px;text-align:center}
.footer-sponsor-visit:hover{background:#941629;color:white}
.footer-sponsor-image{display:flex;align-items:center;justify-content:center;height:150px;background:#fff;padding:14px}
.footer-sponsor-image img{width:100%;height:100%;object-fit:contain}
.footer-sponsor-image span{font-size:15px;font-weight:800;text-align:center}
.footer-sponsor-caption{display:flex;align-items:center;justify-content:space-between;gap:10px;min-height:52px;padding:12px 15px;border-top:1px solid #e9ebef;background:#f7f8fa}
.footer-sponsor-caption strong{font-size:12px;line-height:1.45;font-weight:800;overflow-wrap:anywhere}
.footer-sponsor-caption span{flex-shrink:0;color:#ba1828;font-weight:800}
.footer-sponsor-empty{font-size:13px;color:#bfc7d2;border:1px dashed #505866;border-radius:6px;padding:20px}
.footer-bottom{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:18px;border-top:1px solid #343944;margin:0;padding:20px 0 0;color:#9fa8b6;font-size:11px}
.footer-bottom-links{display:flex;flex-wrap:wrap;gap:14px 24px}
.footer-bottom-links a{color:#c7ced8;font-size:11px}
.footer-weather-credit{font-size:10px;line-height:1.6;color:#87909e;margin:14px 0 0}
.footer-weather-credit a{text-decoration:underline;text-underline-offset:2px}
@media(max-width:900px){
 .footer-main{gap:25px;grid-template-columns:1.2fr .8fr;padding:34px 0}
 .footer-social{grid-column:1/-1}
 .footer-sponsor-grid{grid-template-columns:repeat(3,minmax(0,1fr));gap:11px}
 .footer-sponsor-image{height:125px;padding:10px}
}
@media(max-width:600px){
 .footer{margin-top:45px;padding-bottom:24px}
 .footer-main{grid-template-columns:1fr 1fr;gap:28px 20px;padding:34px 0 31px}
 .footer-identity{grid-column:1/-1}
 .footer-brand strong{font-size:42px}
 .footer-tagline{margin:14px 0;font-size:12px}
 .footer-links h2,.footer-social h2{margin:0 0 12px}
 .footer-social{grid-column:auto}
 .footer-social-link{font-size:11px;padding:9px 10px;gap:4px}
 .footer-social-link .instagram-icon{width:15px;height:15px}
 .footer-sponsors{padding:26px 0 27px}
 .footer-sponsors-header{align-items:flex-start;flex-direction:column;gap:15px}
 .footer-sponsors-header p{font-size:12px}
 .footer-advertise{padding:10px 13px}
 .footer-sponsor-board{padding:11px;border-radius:10px}
 .footer-sponsor-grid{grid-template-columns:repeat(2,minmax(0,1fr));grid-auto-flow:row;gap:10px;overflow:visible}
 .footer-sponsor-card{width:100%;min-width:0}
 .footer-sponsor-card:last-child:nth-child(odd):not(:first-child){grid-column:1/-1;justify-self:center;width:calc((100% - 10px)/2)}
 .footer-sponsor-image{height:104px;padding:8px}
 .footer-sponsor-caption{min-height:60px;padding:9px 8px;gap:3px}
 .footer-sponsor-caption strong{font-size:11px}
 .footer-sponsor-image span{font-size:12px}
 .footer-bottom{gap:14px;padding-top:19px;flex-direction:column;align-items:flex-start}
 .footer-bottom-links{gap:16px}
 .footer-weather-credit{margin-top:17px;font-size:9px}
}
@media(prefers-reduced-motion:reduce){.footer-sponsor-card{transition:none}}
"""

TEMPLATES = {
    'portal_base.html': r"""
{% from 'portal_macros.html' import instagram_icon %}
<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{% block title %}Diário da Notícia | Piauí e região{% endblock %}</title>
<meta name="description" content="{% block description %}Notícias do Piauí, das cidades e do Brasil. Informação e credibilidade no Diário da Notícia.{% endblock %}">
<meta name="theme-color" content="#ba1828">
<meta property="og:locale" content="pt_BR">
{% if request.endpoint == 'inicio' %}
<link rel="canonical" href="https://diario-da-noticia1.onrender.com/">
<meta property="og:type" content="website">
<meta property="og:site_name" content="Diário da Notícia">
<meta property="og:title" content="Diário da Notícia | Notícias do Piauí e Região">
<meta property="og:description" content="Notícias do Piauí, de Picos e da região. Informação com credibilidade no Diário da Notícia.">
<meta property="og:url" content="https://diario-da-noticia1.onrender.com/">
<meta property="og:image" content="https://res.cloudinary.com/vfb51pce/image/upload/c_pad,w_1200,h_630,b_rgb:ffffff/v1791382162/diario-da-noticia/meqhpk6wlchcqifsyx94.png">
<meta property="og:image:secure_url" content="https://res.cloudinary.com/vfb51pce/image/upload/c_pad,w_1200,h_630,b_rgb:ffffff/v1791382162/diario-da-noticia/meqhpk6wlchcqifsyx94.png">
<meta property="og:image:type" content="image/png">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:alt" content="Identidade visual do Diário da Notícia, portal de notícias do Piauí">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="Diário da Notícia | Notícias do Piauí e Região">
<meta name="twitter:description" content="Notícias do Piauí, de Picos e da região. Informação com credibilidade no Diário da Notícia.">
<meta name="twitter:image" content="https://res.cloudinary.com/vfb51pce/image/upload/c_pad,w_1200,h_630,b_rgb:ffffff/v1791382162/diario-da-noticia/meqhpk6wlchcqifsyx94.png">
{% endif %}
<link rel="stylesheet" href="{{ url_for('portal_css') }}">
{% block meta %}{% endblock %}
</head>
<body id="topo-pagina">
<a class="skip" href="#conteudo">Ir para o conteúdo</a>
<div class="developer-credit-top" role="note" aria-label="Créditos de tecnologia">
  <span>Tecnologia desenvolvida por <strong>Reis Tech e Software</strong></span>
</div>
<div class="topline"><div class="wrap"><time>{{ hoje_portal }}</time><div class="weather-widget" aria-label="Previsão do tempo em Picos, PI"><span class="weather-icon" id="weather-icon" aria-hidden="true">🌤️</span><span class="weather-temp" id="weather-temperature">--°C</span><span class="weather-city">Picos, PI</span></div><span>Piauí · Brasil · Informação e credibilidade</span><a href="{{ instagram_url }}" target="_blank" rel="noopener noreferrer" aria-label="Instagram do Diário da Notícia">{{ instagram_icon() }} Instagram ↗</a><a href="{{ url_for('admin') }}">Área da redação</a></div></div>
<section class="weather-forecast" aria-label="Previsão do tempo para Picos, Piauí">
  <div class="wrap">
    <div class="weather-forecast-heading">
      <span>PREVISÃO DO TEMPO <strong>· PICOS (PI)</strong></span>
      <small>Próximos 3 dias</small>
    </div>
    <div class="weather-forecast-days" id="weather-forecast-days" aria-live="polite">
      <p class="weather-forecast-loading">Carregando previsão...</p>
    </div>
  </div>
</section>
<header class="masthead wrap">
<a class="brand" href="{{ url_for('inicio') }}" aria-label="Diário da Notícia — início"><span class="brand-over">DIÁRIO DA</span><strong>NOTÍCIA<span class="brand-dot">.</span></strong><span class="brand-tag">INFORMAÇÃO EM PRIMEIRO LUGAR</span></a>
<form class="search" action="{{ url_for('inicio') }}" method="get" role="search"><label class="sr-only" for="busca-portal">Buscar notícias</label><input id="busca-portal" type="search" name="q" value="{{ busca|default('') }}" placeholder="O que você quer saber?" maxlength="200"><button type="submit">Buscar <span aria-hidden="true">↗</span></button></form>
<div class="redacao"><span class="live-dot"></span> NOTÍCIAS DO PIAUÍ<strong>Seu portal de informação</strong><a href="#patrocinadores">Conheça nossos parceiros ↗</a></div>
</header>
<nav class="nav" aria-label="Editorias"><div class="wrap nav-inner"><a href="{{ url_for('inicio') }}" {% if not categoria_atual|default('') %}class="active"{% endif %}>Início</a>{% for cat in categorias %}<a href="{{ url_for('inicio',categoria=cat) }}" {% if categoria_atual|default('') == cat %}class="active" aria-current="page"{% endif %}>{{ cat }}</a>{% endfor %}</div></nav>
<main id="conteudo" class="wrap">{% block content %}{% endblock %}</main>
<footer class="footer" id="patrocinadores">
<div class="footer-accent" aria-hidden="true"></div>
<div class="wrap">
  <div class="footer-main">
    <section class="footer-identity" aria-label="Sobre o Diário da Notícia">
      <a class="brand footer-brand" href="{{ url_for('inicio') }}" aria-label="Diário da Notícia, página inicial">
        <span class="brand-over">DIÁRIO DA</span>
        <strong>NOTÍCIA<span class="brand-dot">.</span></strong>
      </a>
      <p class="footer-tagline">O Piauí e a região em pauta.<br>Informação e credibilidade, todos os dias.</p>
      <span class="footer-editorial"><span class="live-dot" aria-hidden="true"></span> INFORMAÇÃO REGIONAL</span>
    </section>
    <nav class="footer-links" aria-label="Acesso rápido">
      <h2>Explore o portal</h2>
      <a href="{{ url_for('inicio') }}">Página inicial</a>
      <a href="{{ url_for('inicio',categoria='Piauí') }}">Piauí</a>
      <a href="{{ url_for('inicio',categoria='Política') }}">Política</a>
      <a href="{{ url_for('inicio',categoria='Cidades') }}">Cidades</a>
      <a href="{{ url_for('inicio',categoria='Esportes') }}">Esportes</a>
    </nav>
    <section class="footer-social" aria-label="Redes sociais">
      <h2>Conecte-se</h2>
      <p>Acompanhe as atualizações e fale com a nossa equipe pelo Instagram.</p>
      <a class="footer-social-link" href="{{ instagram_url }}" target="_blank" rel="noopener noreferrer">{{ instagram_icon() }} @diari_odanoticia <span aria-hidden="true">↗</span></a>
    </section>
  </div>
  <section class="footer-sponsors" aria-labelledby="footer-sponsors-title">
    <div class="footer-sponsors-header">
      <div><span class="footer-eyebrow">PARCEIROS DA INFORMAÇÃO</span>
        <h2 id="footer-sponsors-title">Patrocinadores oficiais do Diário da Notícia<span class="footer-title-dot">.</span></h2>
        <p>Faça parte do nosso time e fortaleça a informação regional.</p>
      </div>
      <a class="footer-advertise" href="{{ instagram_url }}" target="_blank" rel="noopener noreferrer">Seja um patrocinador <span aria-hidden="true">↗</span></a>
    </div>
    {% if patrocinadores %}
    <div class="footer-sponsor-board" aria-label="Quadro dos patrocinadores">
      <div class="footer-sponsor-grid">
      {% for p in patrocinadores %}
      <article class="footer-sponsor-card">
        {% if p.link %}<a class="footer-sponsor-content" href="{{ p.link }}" target="_blank" rel="noopener noreferrer sponsored" aria-label="Visitar {{ p.nome }}">{% else %}<div class="footer-sponsor-content">{% endif %}
          <div class="footer-sponsor-image">
            {% if p.imagem %}<img src="{{ p.imagem }}" alt="Publicidade de {{ p.nome }}" loading="lazy">{% else %}<span>{{ p.nome }}</span>{% endif %}
          </div>
          <div class="footer-sponsor-caption"><strong>{{ p.nome }}</strong>{% if p.link %}<span aria-hidden="true">↗</span>{% endif %}</div>
        {% if p.link %}</a>{% else %}</div>{% endif %}
        {% if p.link %}
        <div class="footer-sponsor-linkbox">
          <a class="footer-sponsor-url" href="{{ p.link }}" target="_blank" rel="noopener noreferrer sponsored" title="{{ p.link }}">{{ p.link|replace('https://','')|replace('http://','')|truncate(37,True,'…') }}</a>
          <a class="footer-sponsor-visit" href="{{ p.link }}" target="_blank" rel="noopener noreferrer sponsored">Acessar link ↗</a>
        </div>
        {% endif %}
      </article>
      {% endfor %}
      </div>
    </div>
    {% else %}
    <p class="footer-sponsor-empty">Sua empresa pode fazer parte deste espaço. Entre em contato para anunciar.</p>
    {% endif %}
  </section>
  <div class="footer-bottom">
    <span>© {{ ano_portal }} Diário da Notícia · Todos os direitos reservados.</span>
    <nav class="footer-bottom-links" aria-label="Acessos do rodapé">
      <a href="{{ url_for('admin') }}">Painel da redação</a>
      <a href="#topo-pagina">↑ Voltar ao topo</a>
    </nav>
  </div>
  <p class="footer-weather-credit">Dados meteorológicos: <a href="https://www.met.no/en" target="_blank" rel="noopener noreferrer">MET Norway</a> (CC BY 4.0). Temperatura prevista, sujeita a alterações.</p>
  <div class="developer-credit-footer" role="note">
    <span>Tecnologia desenvolvida por <strong>Reis Tech e Software</strong></span>
  </div>
</div>
</footer>
<script>
document.querySelectorAll('[data-carousel]').forEach(function(area){
 const slides=Array.from(area.querySelectorAll('[data-slide]'));
 if(slides.length<2)return;
 let index=0;
 const count=area.querySelector('[data-count]');
 const interval=3000; // Trocar banners do topo e da lateral a cada 3 segundos
 const prev=area.querySelector('[data-prev]');
 const next=area.querySelector('[data-next]');
 let mouseOver=false;
 let timer=null;

 function show(n){
  index=(n+slides.length)%slides.length;
  slides.forEach(function(slide,i){slide.hidden=i!==index;});
  if(count)count.textContent=(index+1)+' / '+slides.length;
 }

 function autoAdvance(){
  if(!document.hidden && !mouseOver)show(index+1);
 }

 // Alguns celulares simulam 'mouseenter' após um toque e nunca disparam
 // 'mouseleave'. Somente mouse real pode pausar a rotação automática.
 const supportsHover=window.matchMedia &&
  window.matchMedia('(hover: hover) and (pointer: fine)').matches;
 if(supportsHover){
  area.addEventListener('pointerenter',function(event){
   if(event.pointerType==='mouse')mouseOver=true;
  });
  area.addEventListener('pointerleave',function(event){
   if(event.pointerType==='mouse')mouseOver=false;
  });
 }

 function restart(){
  if(timer!==null)window.clearInterval(timer);
  timer=window.setInterval(autoAdvance,interval);
 }

 if(prev)prev.addEventListener('click',function(){
  show(index-1);
  restart();
 });
 if(next)next.addEventListener('click',function(){
  show(index+1);
  restart();
 });

 document.addEventListener('visibilitychange',function(){
  if(!document.hidden)restart();
 });
 show(0);
 restart();
});
</script>
<script>
(function(){
 const temperature=document.getElementById('weather-temperature');
 const icon=document.getElementById('weather-icon');
 if(!temperature)return;
 async function updateWeather(){
  try{
   const response=await fetch('/api/tempo',{cache:'no-store'});
   if(!response.ok)throw Error('Clima indisponível');
   const data=await response.json();
   if(!Number.isFinite(data.temperatura))throw Error('Dados inválidos');
   const symbol=(data.condicao||'').toLowerCase();
   let emoji='🌤️';
   if(symbol.includes('thunder'))emoji='⛈️';
   else if(symbol.includes('rain')||symbol.includes('sleet'))emoji='🌧️';
   else if(symbol.includes('snow'))emoji='❄️';
   else if(symbol.includes('fog'))emoji='🌫️';
   else if(symbol.includes('cloud'))emoji='☁️';
   else if(symbol.includes('clearsky'))emoji='☀️';
   temperature.textContent=Math.round(data.temperatura)+'°C';
   icon.textContent=emoji;

   const forecast=document.getElementById('weather-forecast-days');
   if(forecast && Array.isArray(data.previsao) && data.previsao.length){
     const icons=function(symbol){
       symbol=String(symbol||'').toLowerCase();
       if(symbol.includes('thunder'))return '⛈️';
       if(symbol.includes('rain')||symbol.includes('sleet'))return '🌧️';
       if(symbol.includes('snow'))return '❄️';
       if(symbol.includes('fog'))return '🌫️';
       if(symbol.includes('cloud'))return '☁️';
       if(symbol.includes('clearsky'))return '☀️';
       return '🌤️';
     };
     const fragment=document.createDocumentFragment();
     data.previsao.slice(0,3).forEach(function(day){
       if(!Number.isFinite(day.min)||!Number.isFinite(day.max))return;
       const card=document.createElement('div');
       card.className='weather-forecast-day';
       const picture=document.createElement('span');
       picture.className='weather-day-icon';
       picture.setAttribute('aria-hidden','true');
       picture.textContent=icons(day.condicao);
       const info=document.createElement('div');
       info.className='weather-day-details';
       const title=document.createElement('span');
       title.className='weather-day-title';
       title.textContent=day.dia+' · '+day.data;
       const temps=document.createElement('span');
       temps.className='weather-day-range';
       const max=document.createElement('strong');
       max.textContent=day.max+'°';
       temps.append(max,document.createTextNode(' / '+day.min+'°'));
       info.append(title,temps);
       card.append(picture,info);
       fragment.appendChild(card);
     });
     if(fragment.childNodes.length)forecast.replaceChildren(fragment);
   }
  }catch(error){
   temperature.title='Previsão indisponível no momento';
   const forecast=document.getElementById('weather-forecast-days');
   if(forecast && forecast.querySelector('.weather-forecast-loading'))forecast.querySelector('.weather-forecast-loading').textContent='Previsão temporariamente indisponível';
  }
 }
 updateWeather();
 window.setInterval(updateWeather,900000);
})();
</script>

<!-- Assistente Reis Tech e Software v2: dados reais, sem voz forçada -->
<style>
#reis-assistente{position:fixed;right:12px;bottom:14px;z-index:9999;font:14px Arial,sans-serif;color:#182438}
#reis-abrir{display:flex;align-items:center;gap:8px;background:#b8152c;color:#fff;border:0;border-radius:45px;padding:5px 14px 5px 5px;box-shadow:0 5px 22px #0005;cursor:pointer;font-weight:700}
#reis-abrir svg{width:48px;height:54px;flex-shrink:0;filter:drop-shadow(0 0 4px #13bdfc)}
#reis-painel{position:absolute;bottom:70px;right:0;width:min(350px,calc(100vw - 24px));max-height:min(72vh,600px);overflow:auto;background:#fff;border:1px solid #dbe3ee;border-radius:17px;box-shadow:0 10px 35px #0004;padding:16px}
#reis-painel[hidden]{display:none}#reis-painel p{margin:8px 0;line-height:1.45}
.reis-acoes{display:flex;flex-wrap:wrap;gap:7px;margin:10px 0}
.reis-acoes button,.reis-acoes select{border:1px solid #dbe3ee;border-radius:9px;padding:10px;background:#f3f6fa;color:#162238;cursor:pointer}
.reis-acoes button:first-child{background:#b8152c;color:#fff}
#reis-patrocinadores-texto,#reis-manchetes{background:#f3f6fa;border-radius:10px;padding:10px;line-height:1.5;overflow-wrap:anywhere}
#reis-painel label{display:flex;gap:7px;align-items:center;margin:10px 0;font-size:13px}
#reis-painel small{color:#627184}
@media(max-width:600px){ #reis-assistente{right:10px;bottom:10px}#reis-abrir{padding:3px 7px;border-radius:50%;width:60px;height:60px;justify-content:center}#reis-abrir{width:auto;max-width:calc(100vw - 24px);height:54px;padding:4px 12px 4px 4px;border-radius:30px;gap:5px}#reis-abrir svg{width:40px;height:46px}#reis-abrir span{display:block;font-size:11px;line-height:1.15;max-width:106px;text-align:left;white-space:normal}#reis-painel{bottom:68px;max-height:65vh}}
@media(prefers-reduced-motion:no-preference){ #reis-abrir svg{animation:reis-flutuar 3s ease-in-out infinite}@keyframes reis-flutuar{50%{transform:translateY(-3px)}}}
</style>
<style>
#reis-abrir svg {transform-origin:50% 85%;}
#reis-abrir .reis-mouth {transform-box:fill-box;transform-origin:center;}
#reis-abrir.reis-speaking svg {animation:reis-bob .75s ease-in-out infinite;}
#reis-abrir.reis-speaking .reis-mouth {animation:reis-mouth .24s ease-in-out infinite alternate;}
#reis-abrir.reis-speaking .reis-eyes {animation:reis-glow .8s ease-in-out infinite alternate;}
#reis-abrir.reis-speaking {box-shadow:0 0 0 3px #38bdf8,0 5px 22px #0005;}
#reis-abrir .reis-arm{transform-box:fill-box;transform-origin:top center}
#reis-abrir.reis-speaking .reis-arm{animation:reis-wave .8s ease-in-out infinite alternate}
#reis-abrir.reis-speaking .reis-arm-right{animation-direction:alternate-reverse}
@keyframes reis-wave{from{transform:rotate(-12deg)}to{transform:rotate(18deg)}}
@media(prefers-reduced-motion:reduce){ #reis-abrir.reis-speaking .reis-arm{animation:none}}
@keyframes reis-bob {0%,100%{transform:translateY(0) rotate(-3deg)}50%{transform:translateY(-4px) rotate(3deg)}}
@keyframes reis-mouth {from{transform:scaleY(.55)}to{transform:scaleY(1.65)}}
@keyframes reis-glow {from{opacity:.65}to{opacity:1;filter:drop-shadow(0 0 3px #4de1ff)}}
@media(prefers-reduced-motion:reduce){ #reis-abrir.reis-speaking svg,#reis-abrir.reis-speaking .reis-mouth,#reis-abrir.reis-speaking .reis-eyes{animation:none}}
</style>
<aside id="reis-assistente" aria-label="Assistente Reis Tech e Software">
 <button type="button" id="reis-abrir" aria-expanded="false" aria-controls="reis-painel" aria-label="Abrir assistente Reis Tech e Software">
 <svg viewBox="0 0 80 92" role="img" aria-label="Mascote robótico azul e branco"><path d="M40 11V3" stroke="#38bdf8" stroke-width="4"/><circle cx="40" cy="3" r="3" fill="#38bdf8"/><defs><linearGradient id="reis-metal" x1="0" y1="0" x2="1" y2="1"><stop stop-color="#fff"/><stop offset=".55" stop-color="#cbdcf8"/><stop offset="1" stop-color="#7798c9"/></linearGradient></defs><rect class="reis-head" x="11" y="12" width="58" height="54" rx="23" fill="url(#reis-metal)" stroke="#3b82f6" stroke-width="3"/><rect x="18" y="20" width="44" height="37" rx="15" fill="#071b38"/><path class="reis-eyes" d="M25 36q6-8 12 0M43 36q6-8 12 0" stroke="#4de1ff" stroke-width="4" fill="none" stroke-linecap="round"/><path class="reis-mouth" d="M31 45q9 8 18 0" stroke="#4de1ff" stroke-width="3" fill="none" stroke-linecap="round"/><rect x="4" y="30" width="8" height="19" rx="4" fill="#168aff"/><rect x="68" y="30" width="8" height="19" rx="4" fill="#168aff"/><path d="M22 68h36l10 21H12z" fill="#edf5ff" stroke="#3b82f6" stroke-width="3"/><path class="reis-arm reis-arm-left" d="M19 70L8 82" stroke="#168aff" stroke-width="6" stroke-linecap="round"/><path class="reis-arm reis-arm-right" d="M61 70L72 82" stroke="#168aff" stroke-width="6" stroke-linecap="round"/><path d="M30 77h20" stroke="#168aff" stroke-width="3"/></svg>
 <span>Reis Tech e Software</span></button>
 <section id="reis-painel" hidden aria-label="Painel do assistente">
  <div style="display:flex;justify-content:space-between;gap:8px;align-items:center"><strong>🤖 Reis Tech e Software</strong><button id="reis-fechar" type="button" aria-label="Fechar assistente" style="border:0;background:transparent;font-size:22px;cursor:pointer">×</button></div>
  <div id="reis-chat" role="log" aria-live="polite" style="max-height:220px;overflow:auto;display:grid;gap:8px;margin:12px 0"><div style="background:#eef2f8;padding:10px;border-radius:12px">Olá! Pergunte sobre notícias, cidades, clima, horário ou patrocinadores.</div></div>
  <form id="reis-chat-form" style="display:flex;gap:6px;margin-bottom:8px">
   <input id="reis-pergunta" maxlength="200" required placeholder="Digite sua pergunta..." aria-label="Sua pergunta" style="min-width:0;flex:1;padding:10px;border:1px solid #cdd5df;border-radius:8px">
   <button type="button" id="reis-mic" aria-label="Falar pergunta" style="padding:8px">🎙️</button>
   <button type="submit" style="background:#bd1230;color:white;border:0;border-radius:8px;padding:8px">Enviar</button>
  </form>
  <button type="button" id="reis-continuo" aria-pressed="false" style="margin:6px 0;padding:8px;border-radius:8px">🎙️ Conversa contínua</button>
  <label style="font-size:13px"><input type="checkbox" id="reis-chat-voz" checked> Ler respostas em voz alta</label>
  <p style="font-size:12px">Assistente do portal: respostas baseadas em informações publicadas. O microfone depende do navegador.</p>
  <p id="reis-hora">Consultando horário...</p>
  <label for="reis-cidade">Previsão do tempo para:</label>
  <select id="reis-cidade" style="width:100%;padding:9px;border-radius:8px;border:1px solid #cdd5df">
   <option value="Picos">Picos (PI)</option><option value="Campo Grande do Piauí">Campo Grande do Piauí</option><option value="Monsenhor Hipólito">Monsenhor Hipólito (PI)</option>
  </select>
  <p id="reis-clima" role="status">Consultando previsão...</p>
  <strong>Nossos patrocinadores</strong>
  <div id="reis-patrocinadores-texto" role="status">Carregando...</div>
  <strong style="display:block;margin-top:10px">Últimas manchetes</strong>
  <div id="reis-manchetes">Carregando...</div>
  <label><input type="checkbox" id="reis-auto-patrocinadores"> Anunciar patrocinadores ao chegar à seção</label>
  <p id="reis-status-voz" role="status" style="font-size:12px;color:#596779">A reprodução automática pode depender de autorização do navegador.</p>
  <div class="reis-acoes">
   <button type="button" id="reis-falar">▶ Ouvir boletim</button>
   <button type="button" id="reis-patrocinadores-falar">🔊 Patrocinadores</button>
   <button type="button" id="reis-noticias-falar">📰 Notícias</button>
   <button type="button" id="reis-parar">■ Parar</button>
  </div>
  <small>Voz do dispositivo ou áudio alternativo gratuito. Temperaturas e manchetes consultadas no portal.</small>
 </section>
</aside>
<script>
(function(){
 'use strict';
 const $=id=>document.getElementById(id);
 const patrocinadoresAtivos={{ patrocinadores | default([], true) | map(attribute='nome') | list | tojson }};
 const ultimasManchetes={{ ultimas_assistente | default([], true) | tojson }};
 const botao=$('reis-abrir'),painel=$('reis-painel'),status=$('reis-status-voz');
 const patTexto=patrocinadoresAtivos.length?'Nossos patrocinadores: '+patrocinadoresAtivos.join(', ')+'.':'Nenhum patrocinador ativo no momento.';
 const noticiasTexto=ultimasManchetes.length?'Últimas manchetes: '+ultimasManchetes.join('. ')+'.':'Não há manchetes disponíveis.';
 $('reis-patrocinadores-texto').textContent=patTexto;
 $('reis-manchetes').textContent=noticiasTexto;
 function hora(){return new Intl.DateTimeFormat('pt-BR',{timeZone:'America/Fortaleza',hour:'2-digit',minute:'2-digit'}).format(new Date());}
 function atualizarHora(){$('reis-hora').textContent='Agora são '+hora()+' no Piauí.';}
 let climaTexto='A previsão do tempo não está disponível no momento.';
 const condicao=s=>{s=String(s||'');if(s.includes('thunder'))return 'possibilidade de trovoadas';if(s.includes('rain'))return 'possibilidade de chuva';if(s.includes('cloudy'))return 'céu nublado';if(s.includes('partlycloudy'))return 'céu parcialmente nublado';if(s.includes('clearsky')||s.includes('fair'))return 'tempo aberto';return 'condições variáveis';};
 async function carregarClima(){
  const cidade=$('reis-cidade').value;
  $('reis-clima').textContent='Consultando previsão para '+cidade+'...';
  try{
   const r=await fetch('/api/tempo?cidade='+encodeURIComponent(cidade),{cache:'no-store'});
   if(!r.ok)throw new Error('previsão indisponível');
   const d=await r.json();
   if(typeof d.temperatura!=='number')throw new Error('temperatura ausente');
   climaTexto='Em '+cidade+', temperatura de '+d.temperatura+' graus, com '+condicao(d.condicao)+'.';
   $('reis-clima').textContent=climaTexto;
  }catch(e){climaTexto='Previsão temporariamente indisponível para '+cidade+'.';$('reis-clima').textContent=climaTexto;}
 }
 const audio=new Audio();let pedido=0;
 function animar(falando){botao.classList.toggle('reis-speaking',falando);}
 function pararVoz(){animar(false);pedido++;audio.pause();audio.removeAttribute('src');audio.load();if('speechSynthesis' in window)speechSynthesis.cancel();botao.style.boxShadow='';}
 function falar(texto){
  pararVoz();const atual=pedido;
  function alternativa(){if(atual!==pedido)return;animar(false);status.textContent='Carregando áudio do servidor...';audio.src='/api/voz?texto='+encodeURIComponent(texto.slice(0,1200));audio.play().catch(()=>{if(atual===pedido)status.textContent='Áudio indisponível. Toque novamente ou tente no Chrome.';});}
  audio.onplaying=()=>{if(atual===pedido){animar(true);status.textContent='🔊 Reproduzindo áudio.';}};
  audio.onpause=audio.onwaiting=()=>{if(atual===pedido)animar(false);};
  audio.onended=()=>{if(atual===pedido){animar(false);status.textContent='Áudio concluído.';continuarConversa();}};
  audio.onerror=()=>{if(atual===pedido){animar(false);status.textContent='Não foi possível carregar o áudio. Tente novamente.';}};
  if(!('speechSynthesis' in window)||!('SpeechSynthesisUtterance' in window)||/Instagram|FBAN|FBAV/i.test(navigator.userAgent)){alternativa();return;}
  try{const voz=new SpeechSynthesisUtterance(texto);voz.lang='pt-BR';voz.rate=0.95;
  const disponivel=speechSynthesis.getVoices().find(v=>v.lang.toLowerCase()==='pt-br');
  if(disponivel)voz.voice=disponivel;
  let iniciou=false;let fallback=false;
  const tentar=()=>{if(atual!==pedido||fallback)return;fallback=true;speechSynthesis.cancel();alternativa();};
  voz.onstart=()=>{if(atual!==pedido||fallback)return;iniciou=true;animar(true);status.textContent='🔊 Reproduzindo áudio.';};
  voz.onend=()=>{if(atual===pedido&&!fallback){animar(false);status.textContent='Áudio concluído.';continuarConversa();}};
  voz.onpause=()=>{if(atual===pedido&&!fallback)animar(false);};voz.onresume=()=>{if(atual===pedido&&!fallback)animar(true);};
  voz.onerror=tentar;speechSynthesis.speak(voz);setTimeout(()=>{if(!iniciou)tentar();},2500);
  }catch(e){alternativa();}
 }
 function abrir(){const abrindo=painel.hidden;painel.hidden=!abrindo;botao.setAttribute('aria-expanded',String(abrindo));if(abrindo){atualizarHora();carregarClima();falar('Olá! Eu sou o assistente Reis Tech e Software do Diário da Notícia. '+$('reis-hora').textContent+' Vou apresentar as notícias, o clima e nossos patrocinadores.');}else{desligarConversa();pararVoz();}}
 const chat=$('reis-chat'),campo=$('reis-pergunta');let consultando=false;
 function mensagem(texto,usuario=false,links=[]){const item=document.createElement('div');item.style.cssText='padding:10px;border-radius:12px;overflow-wrap:anywhere;background:'+(usuario?'#dcece0':'#eef2f8');item.textContent=texto;for(const link of links){const a=document.createElement('a');a.href=link.url;a.textContent=link.titulo;a.style.cssText='display:block;margin-top:8px;color:#a30d28;text-decoration:underline';item.appendChild(a);}if(!usuario){const b=document.createElement('button');b.type='button';b.textContent='🔊 Ouvir';b.style.cssText='display:block;margin-top:8px';b.onclick=()=>falar(texto);item.appendChild(b);}chat.appendChild(item);while(chat.children.length>30)chat.firstElementChild.remove();chat.scrollTop=chat.scrollHeight;}
 const normalizar=t=>t.normalize('NFD').replace(/[\u0300-\u036f]/g,'').toLowerCase();
 async function perguntar(){const q=campo.value.trim();if(!q||consultando)return;consultando=true;campo.value='';mensagem(q,true);let resposta='',links=[];try{const n=normalizar(q);if(/\b(hora|horas|horario)\b/.test(n)){resposta='Agora são '+hora()+' no Piauí.';}else if(/\b(clima|tempo|temperatura|previsao|chuva)\b/.test(n)){const cidades=Array.from($('reis-cidade').options);const c=cidades.find(x=>n.includes(normalizar(x.value)));if(c)$('reis-cidade').value=c.value;else if(/\bem\s+/.test(n)){resposta='Tenho previsão para Picos, Campo Grande do Piauí e Monsenhor Hipólito.';}if(!resposta){await carregarClima();resposta=climaTexto;}}else if(/patrocinador|patrocinio|anunciante/.test(n)){resposta=patTexto;}else if(/^(oi|ola|bom dia|boa tarde|boa noite)[!. ]*$/.test(n)){resposta='Olá! Sou o assistente Reis Tech e Software. Como posso ajudar?';}else{const r=await fetch('/api/assistente?q='+encodeURIComponent(q),{cache:'no-store'});if(!r.ok)throw Error();const d=await r.json();resposta=d.resposta;links=d.links||[];}}catch(e){resposta='Não consegui consultar o portal agora. Tente novamente.';}finally{consultando=false;}mensagem(resposta,false,links);if($('reis-chat-voz').checked)falar(resposta);else continuarConversa();}
 $('reis-chat-form').addEventListener('submit',e=>{e.preventDefault();perguntar();});
 let conversa=false,rec=null,retomar=null;
 function desligarConversa(){conversa=false;clearTimeout(retomar);$('reis-continuo').textContent='🎙️ Conversa contínua';$('reis-continuo').setAttribute('aria-pressed','false');if(rec){try{rec.abort();}catch(e){}}}
 function escutar(){if(rec||painel.hidden)return;const R=window.SpeechRecognition||window.webkitSpeechRecognition;if(!R){desligarConversa();mensagem('Reconhecimento de voz indisponível neste navegador. Digite sua pergunta.');return;}pararVoz();try{const atual=new R();rec=atual;atual.lang='pt-BR';let recebeu=false;atual.onresult=e=>{recebeu=true;campo.value=e.results[0][0].transcript.slice(0,200);perguntar();};atual.onerror=()=>{desligarConversa();mensagem('Microfone indisponível ou sem permissão. Digite sua pergunta.');};atual.onend=()=>{rec=null;if(conversa&&!recebeu)desligarConversa();};atual.start();}catch(e){rec=null;desligarConversa();mensagem('Não foi possível iniciar o microfone.');}}
 function continuarConversa(){if(conversa&&!painel.hidden){clearTimeout(retomar);retomar=setTimeout(()=>{if(conversa&&!consultando&&!rec&&!painel.hidden)escutar();},650);}}
 $('reis-mic').addEventListener('click',()=>{desligarConversa();escutar();});
 $('reis-continuo').addEventListener('click',()=>{if(conversa){desligarConversa();pararVoz();return;}conversa=true;$('reis-chat-voz').checked=true;$('reis-continuo').textContent='■ Encerrar conversa';$('reis-continuo').setAttribute('aria-pressed','true');escutar();});
 botao.addEventListener('click',abrir);
 $('reis-fechar').addEventListener('click',()=>{painel.hidden=true;botao.setAttribute('aria-expanded','false');desligarConversa();pararVoz();});
 $('reis-cidade').addEventListener('change',carregarClima);
 $('reis-falar').addEventListener('click',()=>{atualizarHora();falar('Olá! Sou o assistente Reis Tech e Software do Diário da Notícia. '+$('reis-hora').textContent+' '+climaTexto+' '+patTexto+' '+noticiasTexto);});
 $('reis-patrocinadores-falar').addEventListener('click',()=>falar(patTexto));
 $('reis-noticias-falar').addEventListener('click',()=>falar(noticiasTexto));
 $('reis-parar').addEventListener('click',()=>{desligarConversa();pararVoz();status.textContent='Áudio interrompido.';botao.style.boxShadow='';});
 let anunciado=false;
 function anunciar(){if(anunciado||!$('reis-auto-patrocinadores').checked||!patrocinadoresAtivos.length)return;anunciado=true;status.textContent='Seção de patrocinadores alcançada. Solicitando reprodução de voz.';falar(patTexto);}
 const secao=$('patrocinadores');
 if(secao&&'IntersectionObserver' in window)new IntersectionObserver(e=>{if(e.some(x=>x.isIntersecting))anunciar();},{threshold:0.12}).observe(secao);
 $('reis-auto-patrocinadores').addEventListener('change',()=>{
  status.textContent=$('reis-auto-patrocinadores').checked?'Anúncios ativados para esta visita. Desça até os patrocinadores.':'Anúncios automáticos desativados.';
  if(secao&&$('reis-auto-patrocinadores').checked){const r=secao.getBoundingClientRect();if(r.top<innerHeight&&r.bottom>0)anunciar();}
 });
 window.addEventListener('pagehide',()=>{desligarConversa();pararVoz();});
 atualizarHora();setInterval(atualizarHora,60000);
})();
</script>
{% block scripts %}{% endblock %}
</body></html>
""",

    'portal_macros.html': r"""
{% macro instagram_icon() -%}
<svg class="instagram-icon" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true" focusable="false"><rect x="3" y="3" width="18" height="18" rx="5"/><circle cx="12" cy="12" r="4"/><circle cx="17.5" cy="6.5" r="1" fill="currentColor" stroke="none"/></svg>
{%- endmacro %}
{% macro photo(n, eager=false) -%}
<div class="news-photo">{% if n.imagem %}<img src="{{ n.imagem }}" alt="{{ n.titulo }}" {% if eager %}fetchpriority="high" loading="eager"{% else %}loading="lazy"{% endif %}>{% else %}<div class="photo-placeholder" aria-label="Notícia sem foto"><span>DIÁRIO DA</span><strong>NOTÍCIA.</strong></div>{% endif %}</div>
{%- endmacro %}
{% macro card(n, compact=false) -%}
<article class="news-card {% if compact %}compact{% endif %}"><a href="{{ url_for('noticia',id=n.id) }}">{{ photo(n) }}<div class="card-body"><span class="eyebrow">{{ n.categoria }}</span><h3>{{ n.titulo }}</h3><time>{{ n.data_publicacao|data_br }}</time>{% if not compact and n.resumo %}<p>{{ n.resumo|truncate(160) }}</p>{% endif %}</div></a></article>
{%- endmacro %}
{% macro ad(p, lateral=false) -%}
<div class="ad {% if lateral %}ad-side{% endif %}"><span class="ad-label">Publicidade</span>{% if p.link %}<a href="{{ p.link }}" target="_blank" rel="noopener noreferrer sponsored">{% endif %}{% if p.imagem %}<img src="{{ p.imagem }}" alt="{{ p.nome }}" loading="lazy">{% else %}<div class="ad-name">{{ p.nome }}</div>{% endif %}{% if p.link %}</a>{% endif %}</div>
{%- endmacro %}
{% macro ads_side(items) -%}
{% if items %}<div class="ad-side-rotation" data-carousel aria-label="Anúncios rotativos laterais">{% for p in items %}<div data-slide {% if not loop.first %}hidden{% endif %}>{{ ad(p,true) }}</div>{% endfor %}{% if items|length>1 %}<div class="ad-controls"><button type="button" data-prev aria-label="Patrocinador anterior">←</button><span data-count>1 / {{ items|length }}</span><button type="button" data-next aria-label="Próximo patrocinador">→</button></div>{% endif %}</div>{% endif %}
{%- endmacro %}
{% macro ads_top(items) -%}
{% if items %}<section class="ad-top" data-carousel aria-label="Anúncios dos patrocinadores">{% for p in items %}<div data-slide {% if not loop.first %}hidden{% endif %}>{{ ad(p) }}</div>{% endfor %}{% if items|length>1 %}<div class="ad-controls"><button type="button" data-prev aria-label="Anúncio anterior">←</button><span data-count>1 / {{ items|length }}</span><button type="button" data-next aria-label="Próximo anúncio">→</button></div>{% endif %}</section>{% endif %}
{%- endmacro %}
""",

    'index.html': r"""
{% extends 'portal_base.html' %}
{% from 'portal_macros.html' import photo, card, ad, ads_top, ads_side %}
{% block title %}{% if busca %}Busca: {{ busca }}{% elif categoria_atual %}{{ categoria_atual }}{% else %}Diário da Notícia{% endif %} | Notícias do Piauí{% endblock %}
{% block content %}
{{ ads_top(patrocinadores) }}
{% set destaque = noticias and not busca and not categoria_atual and paginacao.page == 1 %}
{% if destaque %}
{% set principal = noticias[0] %}
<div class="headline"><span class="eyebrow">{{ principal.categoria }} · Em destaque</span><h1><a href="{{ url_for('noticia',id=principal.id) }}">{{ principal.titulo }}</a></h1>{% if principal.resumo %}<p>{{ principal.resumo }}</p>{% endif %}</div>
<section class="hero-grid" aria-label="Principais notícias">
<article class="hero-photo"><a href="{{ url_for('noticia',id=principal.id) }}">{{ photo(principal,true) }}</a><time>{{ principal.data_publicacao|data_br }}</time></article>
<div class="hero-list">{% for n in noticias[1:5] %}<article><span class="eyebrow">{{ n.categoria }}</span><h2><a href="{{ url_for('noticia',id=n.id) }}">{{ n.titulo }}</a></h2><time>{{ n.data_publicacao|data_br }}</time></article>{% endfor %}</div>
{% if noticias|length>5 %}{% set n=noticias[5] %}<article class="hero-secondary"><a href="{{ url_for('noticia',id=n.id) }}">{{ photo(n) }}<span class="eyebrow">{{ n.categoria }}</span><h2>{{ n.titulo }}</h2></a><time>{{ n.data_publicacao|data_br }}</time></article>{% endif %}
</section>
{% endif %}
<div class="content-columns"><div>
{% if busca or categoria_atual %}<h1 class="filtered-title">{% if busca %}Resultados para “{{ busca }}”{% else %}{{ categoria_atual }}{% endif %}</h1><p class="filter-summary">{{ paginacao.total }} notícia(s){% if categoria_atual and busca %} em {{ categoria_atual }}{% endif %}. <a class="clear-filter" href="{{ url_for('inicio') }}">Ver todas as notícias</a></p>{% else %}<div class="section-heading"><h2>Últimas notícias</h2><span class="eyebrow">Fique por dentro</span></div>{% endif %}
{% set recentes=noticias[6:] if destaque else noticias %}
{% if recentes %}<div class="news-grid">{% for n in recentes %}{{ card(n) }}{% endfor %}</div>{% elif not noticias %}<div class="empty">{% if busca or categoria_atual %}Nenhuma notícia encontrada. Tente outra palavra ou editoria.{% else %}As notícias publicadas pela redação aparecerão aqui.{% endif %}</div>{% elif destaque %}<p class="filter-summary">Confira os destaques acima e as notícias por editoria abaixo.</p>{% endif %}
{% if paginacao.pages>1 %}<nav class="pagination" aria-label="Páginas de notícias">{% if paginacao.has_prev %}<a href="{{ url_for('inicio',page=paginacao.prev_num,categoria=categoria_atual,q=busca) }}">← Anterior</a>{% endif %}{% for page in paginacao.iter_pages() %}{% if page %}{% if page==paginacao.page %}<span class="current" aria-current="page">{{ page }}</span>{% else %}<a href="{{ url_for('inicio',page=page,categoria=categoria_atual,q=busca) }}">{{ page }}</a>{% endif %}{% else %}<span>…</span>{% endif %}{% endfor %}{% if paginacao.has_next %}<a href="{{ url_for('inicio',page=paginacao.next_num,categoria=categoria_atual,q=busca) }}">Próxima →</a>{% endif %}</nav>{% endif %}
{% for secao in secoes %}<section><div class="section-heading"><h2>{{ secao.nome }}</h2><a href="{{ url_for('inicio',categoria=secao.nome) }}">Ver todas ↗</a></div><div class="section-grid">{% set n=secao.noticias[0] %}<article class="lead-story"><a href="{{ url_for('noticia',id=n.id) }}">{{ photo(n) }}<h2>{{ n.titulo }}</h2></a><time>{{ n.data_publicacao|data_br }}</time></article><div class="section-list">{% for n in secao.noticias[1:] %}{{ card(n,true) }}{% endfor %}</div></div></section>{% if patrocinadores and loop.index%2==0 %}<div class="inline-ad">{{ ad(patrocinadores[((loop.index//2)-1) % (patrocinadores|length)]) }}</div>{% endif %}{% endfor %}
</div><aside class="sidebar" aria-label="Mais notícias e patrocinadores">
{% if patrocinadores %}<h2 class="side-title">Patrocinadores</h2>{{ ads_side(patrocinadores) }}{% endif %}
{% if ultimas %}<h2 class="side-title">Mais recentes</h2><div class="latest-list">{% for n in ultimas %}{{ card(n,true) }}{% endfor %}</div>{% endif %}
<div class="newsletter"><h3>Notícias da sua região</h3><p>Acompanhe as informações do Piauí e das cidades.</p><a href="{{ url_for('inicio',categoria='Cidades') }}">Acompanhar cidades ↗</a></div>
</aside></div>
{% endblock %}
""",

    'noticia.html': r"""
{% extends 'portal_base.html' %}
{% from 'portal_macros.html' import card, ad, ads_top, ads_side, instagram_icon %}
{% block title %}{{ noticia.titulo }} | Diário da Notícia{% endblock %}
{% block description %}{{ noticia.resumo or noticia.titulo }}{% endblock %}
{% block meta %}
<link rel="canonical" href="{{ url_for('noticia',id=noticia.id,_external=true) }}">
<meta property="og:title" content="{{ noticia.titulo }}">
<meta property="og:description" content="{{ noticia.resumo or noticia.titulo }}">
<meta property="og:type" content="article">
<meta property="og:url" content="{{ url_for('noticia',id=noticia.id,_external=true) }}">
<meta property="og:site_name" content="Diário da Notícia">
{% set imagem_original = noticia.imagem if noticia.imagem and noticia.imagem.startswith('https://') else 'https://res.cloudinary.com/vfb51pce/image/upload/v1791382162/diario-da-noticia/meqhpk6wlchcqifsyx94.png' %}
{% set imagem_compartilhar = imagem_original.replace('/image/upload/', '/image/upload/c_pad,w_1200,h_630,b_rgb:ffffff,f_jpg/') if 'res.cloudinary.com/' in imagem_original and '/image/upload/' in imagem_original else imagem_original %}
<meta property="og:image" content="{{ imagem_compartilhar }}">
<meta property="og:image:secure_url" content="{{ imagem_compartilhar }}">
<meta property="og:image:type" content="{{ 'image/jpeg' if 'f_jpg/' in imagem_compartilhar or imagem_compartilhar.lower().split('?')[0].endswith(('.jpg', '.jpeg')) else 'image/png' }}">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:alt" content="{{ noticia.titulo }}">
<meta name="twitter:image" content="{{ imagem_compartilhar }}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{{ noticia.titulo }}">
<meta name="twitter:description" content="{{ (noticia.resumo or noticia.titulo)|truncate(180) }}">
{% endblock %}
{% block content %}
{{ ads_top(patrocinadores) }}
<div class="breadcrumbs"><a href="{{ url_for('inicio') }}">Início</a> / <a href="{{ url_for('inicio',categoria=noticia.categoria) }}">{{ noticia.categoria }}</a></div>
<header class="article-head"><span class="eyebrow">{{ noticia.categoria }}</span><h1>{{ noticia.titulo }}</h1>{% if noticia.resumo %}<p class="summary">{{ noticia.resumo }}</p>{% endif %}<div class="byline"><strong>Redação · Diário da Notícia</strong><time>{{ noticia.data_publicacao|data_br }}</time></div></header>
<div class="content-columns"><article>
{% if noticia.imagem %}<img class="article-image" src="{{ noticia.imagem }}" alt="{{ noticia.titulo }}" fetchpriority="high">{% endif %}
<div class="article-text">{{ (noticia.conteudo or noticia.resumo or '')|urlize(target='_blank', rel='noopener noreferrer') }}</div>
<section class="share" aria-label="Compartilhar notícia">
<h2>Compartilhe esta notícia</h2>
<div class="share-buttons">
<button type="button" id="compartilhar-noticia">Compartilhar notícia</button>
<a class="whatsapp" href="https://wa.me/?text={{ url_for('noticia',id=noticia.id,_external=true,preview='3')|urlencode }}" target="_blank" rel="noopener noreferrer">WhatsApp</a>
<a href="https://www.facebook.com/sharer/sharer.php?u={{ url_for('noticia',id=noticia.id,_external=true)|urlencode }}" target="_blank" rel="noopener noreferrer">Facebook</a>
<button type="button" id="compartilhar-instagram">{{ instagram_icon() }} Compartilhar no Instagram</button>
<button type="button" id="copiar-link">Copiar link</button>
<a href="{{ instagram_url }}" target="_blank" rel="noopener noreferrer">{{ instagram_icon() }} Visitar nosso Instagram ↗</a>
</div>
<p class="share-status">No celular, escolha o Instagram no menu, se ele aparecer. Você também pode copiar o link e colar em uma mensagem ou no adesivo de link dos Stories.</p>
<p class="share-status" id="share-status" role="status" aria-live="polite"></p>
<div id="link-manual" hidden><label for="link-noticia">Link da notícia</label><input id="link-noticia" type="text" readonly value="{{ url_for('noticia',id=noticia.id,_external=true) }}" style="display:block;width:100%;padding:12px;margin-top:8px" onclick="this.select()"></div>
<noscript><p>Use WhatsApp, Facebook ou copie o endereço desta página para compartilhar.</p></noscript>
</section>
{% if patrocinadores %}<div class="inline-ad">{{ ad(patrocinadores[0]) }}</div>{% endif %}
{% if relacionadas %}<section><div class="section-heading"><h2>Leia também</h2><a href="{{ url_for('inicio',categoria=noticia.categoria) }}">{{ noticia.categoria }} ↗</a></div><div class="related-grid">{% for n in relacionadas %}{{ card(n) }}{% endfor %}</div></section>{% endif %}
</article><aside class="sidebar" aria-label="Mais notícias e patrocinadores">{% if patrocinadores %}<h2 class="side-title">Patrocinadores</h2>{{ ads_side(patrocinadores) }}{% endif %}{% if ultimas %}<h2 class="side-title">Mais recentes</h2><div class="latest-list">{% for n in ultimas %}{{ card(n,true) }}{% endfor %}</div>{% endif %}</aside></div>
{% endblock %}
{% block scripts %}<script>
(function(){
 const link={{ url_for('noticia',id=noticia.id,_external=true)|tojson }};
 const titulo={{ noticia.titulo|tojson }};
 const status=document.getElementById('share-status');
 const manual=document.getElementById('link-manual');
 const campo=document.getElementById('link-noticia');
 const instrucaoInstagram='Abra o Instagram e cole em uma mensagem ou no adesivo de link dos Stories.';
 async function copiar(instagram){
   try{
     await navigator.clipboard.writeText(link);
     manual.hidden=true;
     status.textContent='Link copiado!'+(instagram?' '+instrucaoInstagram:'');
   }catch(e){
     manual.hidden=false;
     campo.focus();
     campo.select();
     status.textContent='Selecione e copie o link abaixo.'+(instagram?' '+instrucaoInstagram:'');
   }
 }
 async function compartilhar(instagram){
   status.textContent='';
   if(typeof navigator.share==='function'){
     try{
       await navigator.share({url:link});
       status.textContent='Notícia enviada ao aplicativo escolhido.';
       return;
     }catch(e){
       if(e.name==='AbortError')return;
     }
   }
   await copiar(instagram);
 }
 document.getElementById('copiar-link').addEventListener('click',()=>copiar(false));
 document.getElementById('compartilhar-noticia').addEventListener('click',()=>compartilhar(false));
 document.getElementById('compartilhar-instagram').addEventListener('click',()=>compartilhar(true));
})();
</script>{% endblock %}
""",

    'admin_base.html': r"""
<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{% block title %}Redação | Diário da Notícia{% endblock %}</title>
<link rel="stylesheet" href="{{ url_for('portal_css') }}">
<style>
.admin-header{background:#17191c;color:white;padding:22px 0}.admin-header .wrap{display:flex;align-items:center;justify-content:space-between;gap:20px}.admin-header strong{font-size:20px}.admin-links{display:flex;gap:18px;font-size:13px}.admin-content{max-width:960px;padding:30px 0}.admin-content h1{font-size:28px}.admin-box{border:1px solid #e4e6e9;padding:24px;margin:20px 0;border-radius:6px}.admin-item{padding:18px 0;border-bottom:1px solid #e4e6e9}.admin-item h3{margin-bottom:8px}.admin-item img{max-width:220px;max-height:100px;object-fit:contain;margin:12px 0}.admin-actions{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}.admin-actions form{margin:0}.admin-button{display:inline-block;background:#17191c;color:white;padding:12px 16px;border:0;border-radius:4px;font-size:13px}.admin-button.red{background:#ba1828}.admin-form label{display:block;font-size:13px;font-weight:bold;margin:18px 0 8px}.admin-form input:not([type=hidden]),.admin-form select,.admin-form textarea{width:100%;padding:12px;border:1px solid #cfd3d9;border-radius:4px;font:15px Arial}.admin-form textarea{line-height:1.6}.admin-error{background:#fff0f0;border:1px solid #dba5a5;padding:14px;color:#8a101a}.admin-help{font-size:13px;color:#687078;line-height:1.6}.admin-login{max-width:440px;margin:30px auto}.admin-item .admin-help{overflow-wrap:anywhere}
@media(max-width:600px){.admin-header .wrap{align-items:start;flex-direction:column}.admin-box{padding:18px}.admin-content h1{font-size:24px}}
</style>
</head>
<body>
<header class="admin-header"><div class="wrap"><strong>Diário da Notícia · Redação</strong><nav class="admin-links"><a href="{{ url_for('inicio') }}">Ver portal</a>{% if session.get('admin') %}<a href="{{ url_for('painel') }}">Painel</a><a href="{{ url_for('sair') }}">Sair</a>{% endif %}</nav></div></header>
<main class="wrap admin-content">
{% if erro %}<p class="admin-error" role="alert">{{ erro }}</p>{% endif %}
{% block content %}{% endblock %}
</main>
</body>
</html>
""",

    'login.html': r"""
{% extends 'admin_base.html' %}
{% block content %}
<section class="admin-box admin-login">
<h1>Entrar na redação</h1>
<form class="admin-form" method="post">
<input type="hidden" name="_csrf_token" value="{{ csrf_token() }}">
<label for="usuario">Usuário</label>
<input id="usuario" name="usuario" autocomplete="username" required>
<label for="senha">Senha</label>
<input id="senha" type="password" name="senha" autocomplete="current-password" required>
<div class="admin-actions"><button class="admin-button red" type="submit">Entrar</button></div>
</form>
<div class="admin-actions"><button class="admin-button" type="button" onclick="runPasskey('login')">Entrar com biometria / passkey</button></div>
<p class="admin-help">É necessário cadastrar uma passkey primeiro, no painel após entrar com senha. O celular pode usar rosto, digital ou PIN.</p>
<p id="passkey-status" role="status" aria-live="polite"></p>
<script>window.passkeyCsrfToken = {{ csrf_token() | tojson }};</script>
<script src="{{ url_for('static', filename='js/passkeys.js') }}" defer></script>
</section>
{% endblock %}
""",

    'nova_noticia.html': r"""
{% extends 'admin_base.html' %}
{% block content %}
{% set editando=noticia is defined %}
<h1>{{ 'Editar notícia' if editando else 'Nova notícia' }}</h1>
<form class="admin-form admin-box" method="post" enctype="multipart/form-data">
<input type="hidden" name="_csrf_token" value="{{ csrf_token() }}">
<label for="categoria">Editoria</label>
<select name="categoria" id="categoria" required>
{% set escolhida=request.form.get('categoria',noticia.categoria if editando else '') %}
<option value="">Selecione</option>
{% for cat in categorias %}<option value="{{ cat }}" {% if escolhida==cat %}selected{% endif %}>{{ cat }}</option>{% endfor %}
</select>
<label for="titulo">Título</label>
<input id="titulo" name="titulo" maxlength="250" value="{{ request.form.get('titulo',noticia.titulo if editando else '') }}" required>
<label for="resumo">Resumo</label>
<textarea id="resumo" name="resumo" rows="3" required>{{ request.form.get('resumo',(noticia.resumo or '') if editando else '') }}</textarea>
<label for="conteudo">Texto completo</label>
<textarea id="conteudo" name="conteudo" rows="14" required>{{ request.form.get('conteudo',(noticia.conteudo or '') if editando else '') }}</textarea>
{% if editando and noticia.imagem %}<p class="admin-help">Imagem atual</p><img src="{{ noticia.imagem }}" alt="Imagem atual" style="max-height:200px">{% endif %}
<label for="imagem">{{ 'Trocar imagem (opcional)' if editando else 'Imagem (opcional)' }}</label>
<input id="imagem" name="imagem" type="file" accept="image/jpeg,image/png,image/webp">
<p class="admin-help">JPG, PNG ou WEBP, até 10 MB. As fotos são salvas no Cloudinary.</p>
<div class="admin-actions"><button class="admin-button red" type="submit">Salvar notícia</button><a class="admin-button" href="{{ url_for('painel') }}">Voltar ao painel</a></div>
</form>
{% endblock %}
""",

    'editar_noticia.html': r"""
{% extends 'admin_base.html' %}
{% block content %}
{% set editando=noticia is defined %}
<h1>{{ 'Editar notícia' if editando else 'Nova notícia' }}</h1>
<form class="admin-form admin-box" method="post" enctype="multipart/form-data">
<input type="hidden" name="_csrf_token" value="{{ csrf_token() }}">
<label for="categoria">Editoria</label>
<select name="categoria" id="categoria" required>
{% set escolhida=request.form.get('categoria',noticia.categoria if editando else '') %}
<option value="">Selecione</option>
{% for cat in categorias %}<option value="{{ cat }}" {% if escolhida==cat %}selected{% endif %}>{{ cat }}</option>{% endfor %}
</select>
<label for="titulo">Título</label>
<input id="titulo" name="titulo" maxlength="250" value="{{ request.form.get('titulo',noticia.titulo if editando else '') }}" required>
<label for="resumo">Resumo</label>
<textarea id="resumo" name="resumo" rows="3" required>{{ request.form.get('resumo',(noticia.resumo or '') if editando else '') }}</textarea>
<label for="conteudo">Texto completo</label>
<textarea id="conteudo" name="conteudo" rows="14" required>{{ request.form.get('conteudo',(noticia.conteudo or '') if editando else '') }}</textarea>
{% if editando and noticia.imagem %}<p class="admin-help">Imagem atual</p><img src="{{ noticia.imagem }}" alt="Imagem atual" style="max-height:200px">{% endif %}
<label for="imagem">{{ 'Trocar imagem (opcional)' if editando else 'Imagem (opcional)' }}</label>
<input id="imagem" name="imagem" type="file" accept="image/jpeg,image/png,image/webp">
<p class="admin-help">JPG, PNG ou WEBP, até 10 MB. As fotos são salvas no Cloudinary.</p>
<div class="admin-actions"><button class="admin-button red" type="submit">Salvar notícia</button><a class="admin-button" href="{{ url_for('painel') }}">Voltar ao painel</a></div>
</form>
{% endblock %}
""",

    'novo_patrocinador.html': r"""
{% extends 'admin_base.html' %}
{% block content %}
<h1>Novo patrocinador</h1>
<form class="admin-form admin-box" method="post" enctype="multipart/form-data">
<input type="hidden" name="_csrf_token" value="{{ csrf_token() }}">
<label for="nome">Nome da empresa</label>
<input id="nome" name="nome" maxlength="200" value="{{ request.form.get('nome','') }}" required>
<label for="imagem">Banner do patrocinador</label>
<input id="imagem" type="file" name="imagem" accept="image/jpeg,image/png,image/webp" required>
<p class="admin-help">Envie JPG, PNG ou WEBP com até 10 MB. O anúncio aparece no topo, na lateral e nos espaços de publicidade do portal.</p>
<label for="link">Link do anunciante (opcional — aparece abaixo do cartão)</label>
<input id="link" name="link" type="url" placeholder="https://..." value="{{ request.form.get('link','') }}">
<div class="admin-actions"><button class="admin-button red" type="submit">Cadastrar patrocinador</button><a class="admin-button" href="{{ url_for('painel') }}">Voltar ao painel</a></div>
</form>
{% endblock %}
""",

    'editar_patrocinador.html': r"""
{% extends 'admin_base.html' %}
{% block content %}
<h1>Editar patrocinador</h1>
<p class="admin-help">O link cadastrado aparece abaixo do cartão desse patrocinador.</p>
{% if erro %}<p class="admin-help" role="alert" style="color:#b7192e">{{ erro }}</p>{% endif %}
<form class="admin-form admin-box" method="post">
<input type="hidden" name="_csrf_token" value="{{ csrf_token() }}">
<label for="nome">Nome da empresa</label>
<input id="nome" name="nome" maxlength="200" value="{{ request.form.get('nome', patrocinador.nome) }}" required>
<label for="link">Link da empresa (opcional)</label>
<input id="link" name="link" type="url" value="{{ request.form.get('link', patrocinador.link or '') }}" placeholder="https://exemplo.com.br">
<p class="admin-help">Use o endereço completo. Pode ser site, Instagram ou WhatsApp. Deixe vazio para ocultar o link.</p>
<div class="admin-actions"><button type="submit" class="admin-button red">Salvar alterações</button><a class="admin-button" href="{{ url_for('painel') }}">Voltar ao painel</a></div>
</form>
{% endblock %}
""",

    'painel.html': r"""
{% extends 'admin_base.html' %}
{% block content %}
<h1>Painel da redação</h1>
<p class="admin-help">Gerencie notícias e patrocinadores do portal.</p>
<section class="admin-box">
<h2>Entrar com biometria no celular</h2>
<p class="admin-help">Cadastre uma passkey neste aparelho para acessar o painel sem digitar a senha. O dispositivo poderá solicitar rosto, digital ou PIN.</p>
<div class="admin-actions"><button class="admin-button" type="button" onclick="runPasskey('register')">Cadastrar este dispositivo</button></div>
<p id="passkey-status" role="status" aria-live="polite"></p>
<script>window.passkeyCsrfToken = {{ csrf_token() | tojson }};</script>
<script src="{{ url_for('static', filename='js/passkeys.js') }}" defer></script>
</section>
<div class="admin-actions"><a class="admin-button red" href="{{ url_for('nova_noticia') }}">+ Nova notícia</a><a class="admin-button" href="{{ url_for('novo_patrocinador') }}">+ Novo patrocinador</a></div>
<section class="admin-box">
<h2>Notícias · {{ noticias|length }}</h2>
{% for n in noticias %}
<article class="admin-item">
<span class="eyebrow">{{ n.categoria }}</span>
<h3><a href="{{ url_for('noticia',id=n.id) }}">{{ n.titulo }}</a></h3>
<time>{{ n.data_publicacao|data_br }}</time>
<div class="admin-actions">
<a class="admin-button" href="{{ url_for('editar_noticia',id=n.id) }}">Editar</a>
<form method="post" action="{{ url_for('excluir_noticia',id=n.id) }}" onsubmit="return confirm('Excluir esta notícia?');">
<input type="hidden" name="_csrf_token" value="{{ csrf_token() }}">
<button class="admin-button red" type="submit">Excluir</button>
</form>
</div>
</article>
{% else %}
<p>Nenhuma notícia cadastrada.</p>
{% endfor %}
</section>
<section class="admin-box">
<h2>Patrocinadores · {{ patrocinadores|length }}</h2>
<p class="admin-help">Pause um anúncio para ocultá-lo sem apagar o cadastro.</p>
{% for p in patrocinadores %}
<article class="admin-item">
<h3>{{ p.nome }}</h3>
<p class="admin-help">{{ 'Ativo — aparece no portal' if p.ativo else 'Pausado — não aparece no portal' }}</p>
{% if p.imagem %}<img src="{{ p.imagem }}" alt="{{ p.nome }}">{% endif %}
{% if p.link %}<p class="admin-help">{{ p.link }}</p>{% endif %}
<div class="admin-actions">
<a class="admin-button" href="{{ url_for('editar_patrocinador',id=p.id) }}">Editar nome / link</a>
<form method="post" action="{{ url_for('alternar_patrocinador',id=p.id) }}">
<input type="hidden" name="_csrf_token" value="{{ csrf_token() }}">
<button class="admin-button" type="submit">{{ 'Pausar anúncio' if p.ativo else 'Ativar anúncio' }}</button>
</form>
<form method="post" action="{{ url_for('excluir_patrocinador',id=p.id) }}" onsubmit="return confirm('Excluir este patrocinador? Para ocultar, use Pausar anúncio.');">
<input type="hidden" name="_csrf_token" value="{{ csrf_token() }}">
<button class="admin-button red" type="submit">Excluir</button>
</form>
</div>
</article>
{% else %}
<p>Nenhum patrocinador cadastrado.</p>
{% endfor %}
</section>
{% endblock %}
"""
}

app.jinja_loader = DictLoader(TEMPLATES)


@app.route('/portal.css')
def portal_css():
    return Response(PORTAL_CSS, mimetype='text/css')


# Audio fallback: bounded input, cache and concurrency limit.
from io import BytesIO
from functools import lru_cache
from threading import BoundedSemaphore
from gtts import gTTS

_voz_slots = BoundedSemaphore(2)

@lru_cache(maxsize=32)
def _gerar_voz(texto):
    buffer = BytesIO()
    gTTS(text=texto, lang='pt', tld='com.br', timeout=(4, 8)).write_to_fp(buffer)
    return buffer.getvalue()

@app.get('/api/voz')
def api_voz():
    texto = request.args.get('texto', '').strip()
    if not texto or len(texto) > 1200:
        return jsonify(erro='Texto inválido'), 400
    if not _voz_slots.acquire(blocking=False):
        return jsonify(erro='Áudio ocupado'), 429
    try:
        return Response(_gerar_voz(texto), mimetype='audio/mpeg',
                        headers={'Cache-Control': 'private, max-age=300'})
    except Exception:
        return jsonify(erro='Áudio temporariamente indisponível'), 503
    finally:
        _voz_slots.release()

import re
import unicodedata

@app.get('/api/assistente')
def api_assistente():
    pergunta = request.args.get('q', '').strip()
    if not pergunta or len(pergunta) > 200:
        return jsonify(resposta='Digite uma pergunta de até 200 caracteres.', links=[]), 400
    normal = ''.join(c for c in unicodedata.normalize('NFD', pergunta.lower()) if not unicodedata.combining(c))
    gerais = {'quais','qual','sao','sobre','noticias','noticia','ultimas','ultima','mais','recentes','recente','hoje','portal','me','mostre','fale','tem','aconteceu','acontecendo','esta','estao','que','como','onde','para','uma','das','dos','com','diario','noticia','por','favor','quero','saber'}
    termos = [t for t in re.findall(r'[^\W_]+', pergunta.lower()) if len(t)>2 and ''.join(c for c in unicodedata.normalize('NFD',t) if not unicodedata.combining(c)) not in gerais][:8]
    stmt = db.select(Noticia)
    if termos:
        filtros = []
        for termo in termos:
            padrao = '%' + termo + '%'
            filtros.append(or_(Noticia.titulo.ilike(padrao), Noticia.categoria.ilike(padrao), Noticia.resumo.ilike(padrao)))
        from sqlalchemy import and_
        stmt = stmt.where(and_(*filtros))
    elif not re.search(r'noticia|manchete|novidade|acontece', normal):
        return jsonify(resposta='Posso consultar notícias publicadas, cidades, horário, previsão do tempo e patrocinadores. Faça uma pergunta sobre o portal.', links=[])
    noticias = db.session.scalars(stmt.order_by(Noticia.data_publicacao.desc(), Noticia.id.desc()).limit(3)).all()
    if not noticias:
        return jsonify(resposta='Não encontrei notícias publicadas para essa pergunta. Tente o nome da cidade ou uma palavra-chave.', links=[])
    return jsonify(resposta='Encontrei estas notícias no Diário da Notícia: ' + '. '.join(n.titulo for n in noticias) + '.', links=[{'titulo':n.titulo,'url':url_for('noticia',id=n.id)} for n in noticias])

from passkeys import install_passkeys
install_passkeys(app, db)


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)
