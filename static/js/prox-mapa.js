/* prox-mapa.js - mapa da pagina /proximidade/ (Leaflet + tiles do OpenStreetMap).

   Le os dados do json_script #prox-mapa-dados (o ponto de partida e as linhas
   da pagina, ja resolvidos na view) e, sob demanda, a densidade do raio em
   /proximidade/mapa/. Nao faz query por conta propria: sem dado, nao desenha.

   Por que agrupar: a coordenada da empresa e a do CEP, e um CEP concentra
   milhares de empresas no mesmo ponto (Joinville/10 km: mediana de 27 e maximo
   de 5.333 por CEP). Um marcador por empresa empilharia a pagina 1 inteira em
   1-2 pontos, entao cada bolha e um conjunto de empresas do mesmo CEP. */
(function () {
    'use strict';

    var el = document.getElementById('prox-mapa');
    var dadosEl = document.getElementById('prox-mapa-dados');
    if (!el || !dadosEl || typeof L === 'undefined') return;

    var dados;
    try {
        dados = JSON.parse(dadosEl.textContent);
    } catch (e) {
        return;
    }
    if (!dados || !dados.origem) return;

    var origem = [Number(dados.origem.lat), Number(dados.origem.lon)];
    if (!isFinite(origem[0]) || !isFinite(origem[1])) return;

    var status = document.getElementById('prox-mapa-status');
    var toggle = document.getElementById('prox-mapa-densidade');

    function esc(txt) {
        return String(txt == null ? '' : txt).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
        });
    }

    function fmt(n) {
        var v = Number(n);
        return isFinite(v) ? v.toLocaleString('pt-BR') : '0';
    }

    function km(n) {
        return (Number(n) || 0).toFixed(2).replace('.', ',') + ' km';
    }

    function cnpj(n) {
        var t = String(n || '');
        if (t.length !== 14) return t;
        return t.slice(0, 2) + '.' + t.slice(2, 5) + '.' + t.slice(5, 8) + '/' +
            t.slice(8, 12) + '-' + t.slice(12, 14);
    }

    function textoPrecisao(precisao) {
        if (precisao === 'exato') return 'endereço localizado';
        if (precisao === 'rua') return 'referência da rua';
        return 'centro do CEP';
    }

    function distanciaKm(lat1, lon1, lat2, lon2) {
        var rad = Math.PI / 180;
        var dLat = (lat2 - lat1) * rad;
        var dLon = (lon2 - lon1) * rad;
        var a = Math.sin(dLat / 2) * Math.sin(dLat / 2) +
            Math.cos(lat1 * rad) * Math.cos(lat2 * rad) *
            Math.sin(dLon / 2) * Math.sin(dLon / 2);
        return 6371 * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
    }

    function aviso(txt) {
        if (status) status.textContent = txt || '';
    }

    var carregandoMapa = document.getElementById('prox-mapa-carregando');
    var carregandoContador = 0;
    function mostrarCarregando() {
        carregandoContador += 1;
        if (carregandoMapa) carregandoMapa.hidden = false;
        if (el) {
            el.setAttribute('aria-busy', 'true');
            el.classList.add('prox-mapa--carregando');
        }
    }
    function esconderCarregando() {
        carregandoContador = Math.max(0, carregandoContador - 1);
        if (carregandoContador === 0) {
            if (carregandoMapa) carregandoMapa.hidden = true;
            if (el) {
                el.setAttribute('aria-busy', 'false');
                el.classList.remove('prox-mapa--carregando');
            }
        }
    }

    // Fundo proprio: o BC250 do IBGE (limite de municipio, mancha urbana e
    // rodovia), gerado por scripts/gera_mapa_bc250.py em static/mapa/<camada>_<UF>.geojson.
    // Nao existe tile de terceiro: o servidor publico do OSM bloqueia rajadas
    // (403 "Access blocked" servido em HTTP 200) e a politica dele permite
    // retirar o acesso de servico comercial sem aviso.
    //
    // center/zoom no construtor: sem uma view o mapa fica "nao carregado" e os
    // layers so entram no onAdd do evento load - ai getBounds() do circulo
    // estoura (this._map undefined). Bug pego com screenshot em 24/11/2026.
    var TOQUE = false;
    try {
        TOQUE = window.matchMedia('(pointer: coarse)').matches;
    } catch (e) { TOQUE = false; }
    var mapa = L.map(el, {
        center: origem,
        zoom: 13,
        scrollWheelZoom: false,
        preferCanvas: true,
        attributionControl: false
    });
    mapa.attributionControl = L.control.attribution({ prefix: false }).addTo(mapa);
    mapa.attributionControl.addAttribution('Base: IBGE · BC250 2026 (1:250.000)');

    // A partir de ~300 m de escala (zoom 16) os marcadores ficam translucidos
    // para o mapa de ruas continuar legivel por baixo.
    function atualizarTranslucidez() {
        el.classList.toggle('prox-mapa--translucido', mapa.getZoom() >= 16);
    }
    mapa.on('zoomend', atualizarTranslucidez);
    atualizarTranslucidez();
    // Zoom com Ctrl (ou Cmd) + rolagem: a roda sozinha continua rolando a
    // pagina, que e o comportamento esperado num mapa embutido.
    el.addEventListener('wheel', function (evento) {
        if (!evento.ctrlKey && !evento.metaKey) return;
        evento.preventDefault();
        var passo = evento.deltaY > 0 ? -1 : 1;
        mapa.setZoomAround(mapa.mouseEventToLatLng(evento), mapa.getZoom() + passo);
    }, { passive: false });

    // Escala em metros/km no canto inferior: ajuda a ler o raio no zoom atual.
    L.control.scale({ metric: true, imperial: false, position: 'bottomleft' })
        .addTo(mapa);

    mapa.createPane('baseMapa');
    mapa.getPane('baseMapa').style.zIndex = 210;
    var rendererBase = L.svg({ pane: 'baseMapa' });
    var ESTILO_MUNICIPIO = { color: '#b3c1d1', weight: 1.2, fillColor: '#f2f5f9', fillOpacity: 1 };
    var ESTILO_URBANO = { color: '#cfd8e3', weight: 0.6, fillColor: '#dfe6ef', fillOpacity: 1 };
    var ESTILO_RODOVIA = { color: '#8fa0b4', weight: 1.3, opacity: 0.95 };
    // Mapa de rua (zoom de quadra): OpenFreeMap (vetorial, sem chave, uso
    // comercial permitido, sem limite). E o fundo principal; o BC250 entra
    // como fallback se o estilo nao carregar (rede/WebGL) - ver carregarRua.
    var ESTILO_RUA = 'https://tiles.openfreemap.org/styles/liberty';

    function camadaBase(nome, uf, estilo) {
        var url = '/static/mapa/' + nome + '_' + uf + '.geojson';
        return fetch(url, { credentials: 'same-origin' }).then(function (resposta) {
            if (!resposta.ok) throw new Error(url + ': ' + resposta.status);
            return resposta.json();
        }).then(function (dadosBase) {
            return L.geoJSON(dadosBase, {
                renderer: rendererBase,
                style: estilo,
                interactive: false
            }).addTo(mapa);
        });
    }

    // Rotulos de cidade: o BC250 nao tem nome de rua, mas tem a sede municipal
    // (lml_cidade_p). Aparecem a partir de zoom 10, senao viram uma nuvem de
    // texto no raio de 100 km.
    var camadaCidades = L.layerGroup();
    function camadaCidade(uf) {
        var url = '/static/mapa/cidades_' + uf + '.geojson';
        return fetch(url, { credentials: 'same-origin' }).then(function (resposta) {
            if (!resposta.ok) throw new Error(url + ': ' + resposta.status);
            return resposta.json();
        }).then(function (dadosCidades) {
            L.geoJSON(dadosCidades, {
                pointToLayer: function (feicao, latlng) {
                    var nome = (feicao.properties && feicao.properties.nome) || '';
                    return L.marker(latlng, {
                        interactive: false,
                        icon: L.divIcon({
                            className: 'prox-mapa__cidade',
                            html: esc(nome),
                            iconSize: null,
                            iconAnchor: [0, 0]
                        })
                    });
                }
            }).addTo(camadaCidades);
        });
    }

    function carregarBC250() {
        var ufs = dados.ufs || [];
        if (!ufs.length) {
            aviso('Base cartográfica indisponível para este ponto.');
            return;
        }
        var tarefas = [];
        ufs.forEach(function (uf) {
            tarefas.push(camadaBase('municipios', uf, ESTILO_MUNICIPIO));
            tarefas.push(camadaBase('urbano', uf, ESTILO_URBANO));
            tarefas.push(camadaBase('rodovias', uf, ESTILO_RODOVIA));
            tarefas.push(camadaCidade(uf));
        });
        Promise.all(tarefas).catch(function () {
            aviso('Base cartográfica indisponível agora; os pontos e o raio continuam na tela.');
        });
    }
    function carregarRua() {
        if (typeof L.maplibreGL !== 'function') return false;
        var camadaRua;
        try {
            camadaRua = L.maplibreGL({
                style: ESTILO_RUA,
                attribution: 'OpenFreeMap · OpenMapTiles · OpenStreetMap'
            });
            camadaRua.addTo(mapa);
        } catch (e) {
            return false;
        }
        var gl = null;
        try {
            gl = camadaRua.getMaplibreMap();
        } catch (e) {
            gl = null;
        }
        if (!gl) return false;
        // O estilo pode demorar em rede lenta. Antes de cair para o BC250,
        // espera o evento load; o timeout so e' o ultimo recurso.
        var estiloPronto = false;
        try {
            gl.on('load', function () { estiloPronto = true; });
            if (gl.isStyleLoaded()) estiloPronto = true;
        } catch (e) {
            estiloPronto = false;
        }
        // 20 s: o timeout antigo de 8 s tirava o mapa de rua mesmo quando o
        // estilo ainda estava carregando (principalmente em SP/Curitiba).
        window.setTimeout(function () {
            if (estiloPronto || gl.isStyleLoaded()) return;
            try {
                mapa.removeLayer(camadaRua);
            } catch (e) { /* ja saiu */ }
            carregarBC250();
            aviso('Mapa de rua indisponível; usando a base do IBGE (BC250).');
        }, 20000);
        return true;
    }

    if (!carregarRua()) carregarBC250();

    // Aviso na tela de em que modo o mapa esta (areas x pontos de endereco).
    var elModo = document.getElementById('prox-mapa-modo');
    function atualizarModo() {
        if (!elModo) return;
        var z = mapa.getZoom();
        if (el.getAttribute('data-filtrado') === '1') {
            elModo.textContent = z >= ZOOM_PONTOS
                ? 'Empresas do filtro no mapa (zoom ' + z + ')'
                : 'Empresas do filtro agrupadas por área';
            elModo.classList.add('prox-mapa__modo--ativo');
            return;
        }
        if (z >= ZOOM_PONTOS) {
            elModo.textContent = 'Pontos por endereço (zoom ' + z + ')';
            elModo.classList.add('prox-mapa__modo--ativo');
        } else {
            elModo.textContent = 'Concentração por área · aproxime para endereços';
            elModo.classList.remove('prox-mapa__modo--ativo');
        }
    }

    function alternarCidades() {
        var visivel = mapa.hasLayer(camadaCidades);
        if (mapa.getZoom() >= 10 && !visivel) camadaCidades.addTo(mapa);
        else if (mapa.getZoom() < 10 && visivel) mapa.removeLayer(camadaCidades);
    }
    mapa.on('zoomend', alternarCidades);
    mapa.on('zoomend', atualizarModo);
    window.setTimeout(alternarCidades, 400);
    atualizarModo();

    // Raio da busca e o ponto de partida (que tambem pode ser um CEP/cidade,
    // ou seja, aproximado).
    var raioKm = Number(dados.raio) || 1;
    var circulo = L.circle(origem, {
        radius: raioKm * 1000,
        color: '#0F766E',
        weight: 1.5,
        opacity: 0.7,
        dashArray: '6 6',
        fillColor: '#0F766E',
        fillOpacity: 0.04,
        interactive: false
    }).addTo(mapa);

    // Pino de verdade (divIcon com Bootstrap Icons, ja carregado na pagina) em
    // vez de circulo: as empresas da pagina quase sempre caem no mesmo CEP do
    // ponto de partida (medido: 1-2 coordenadas nas 20 linhas), e um circulo de
    // 8 px esconderia as bolhas embaixo dele.
    var pinoOrigem = L.marker(origem, {
        icon: L.divIcon({
            className: 'prox-mapa__pin',
            html: '<i class="bi bi-geo-alt-fill" aria-hidden="true"></i>',
            iconSize: [28, 28],
            iconAnchor: [14, 26]
        }),
        title: 'Ponto de partida: ' + (dados.origem.rotulo || '')
    }).addTo(mapa).bindTooltip(
        'Ponto de partida: ' + esc(dados.origem.rotulo || ''),
        { direction: 'top', offset: [0, -22] }
    );
    if (dados.origem.cnpj) {
        var urlOrigem = '/empresa/' + encodeURIComponent(dados.origem.cnpj) + '/';
        pinoOrigem.bindPopup(
            '<div class="prox-mapa__popup"><strong>' +
            esc(dados.origem.rotulo || 'Empresa de partida') + '</strong>' +
            '<a class="btn btn-sm btn-primary prox-mapa__popup-link" href="' +
            urlOrigem + '">Abrir ficha</a></div>');
    }

    // ---------------------------------------------------------- pontos
    // Funcao reutilizada pela pagina (20 resultados) e pelo botao "mostrar
    // todos" (recorte filtrado completo, sob demanda).
    var camadaPagina = L.featureGroup();
    var gruposPagina = [];
    var camadaCelulas = L.layerGroup();
    var pontosFiltradosAtuais = null;
    var celulasPedidas = false;
    var ultimaChaveCelulas = '';
    var tokenCelulas = 0;
    var retryFiltradoTimer = null;
    var tokenPontos = 0;

    function coordenadaDe(ponto) {
        // O CNEFE (c_estab_geo) pode ter a coordenada exata do endereco mesmo
        // quando o centro do CEP fica a mais de 1 km (caso de Piçarras, CEP
        // generico). Para o mapa, priorize o endereco; sem ele, usa o CEP.
        var latE = Number(ponto.lat_endereco);
        var lonE = Number(ponto.lon_endereco);
        if (ponto.lat_endereco !== null && ponto.lat_endereco !== undefined
                && ponto.lon_endereco !== null && ponto.lon_endereco !== undefined
                && isFinite(latE) && isFinite(lonE)) {
            return { lat: latE, lon: lonE,
                     precisao: ponto.precisao_endereco || 'rua' };
        }
        return { lat: Number(ponto.lat), lon: Number(ponto.lon),
                 precisao: ponto.precisao || 'cep' };
    }

    var pontosMapaAtuais = [];
    var pontosZoomAtuais = [];
    var camadaDestaque = L.layerGroup().addTo(mapa);
    var statusBusca = document.getElementById('prox-mapa-busca-status');

    function avisoBusca(texto, erro) {
        if (!statusBusca) return;
        statusBusca.hidden = !texto;
        statusBusca.textContent = texto || '';
        statusBusca.classList.toggle('is-erro', !!erro);
    }

    function pontosParaBusca() {
        var vistos = {};
        var itens = [];
        pontosMapaAtuais.concat(pontosZoomAtuais).forEach(function (p) {
            var chave = String(p.cnpj || '') + '|' + String(p.lat) + ',' + String(p.lon);
            if (vistos[chave]) return;
            vistos[chave] = true;
            itens.push(p);
        });
        return itens;
    }

    function normalizarBusca(texto) {
        return String(texto || '').normalize('NFD')
            .replace(/[\u0300-\u036f]/g, '')
            .toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
    }

    function destacarEmpresa(lat, lon, nome, cnpjEmpresa, precisao) {
        lat = Number(lat); lon = Number(lon);
        if (!isFinite(lat) || !isFinite(lon)) return;
        camadaDestaque.clearLayers();
        var marca = L.circleMarker([lat, lon], {
            radius: 12, color: '#B91C1C', weight: 3,
            fillColor: '#F97316', fillOpacity: 0.95
        });
        var rotulo = (nome || cnpj(cnpjEmpresa) || 'Empresa localizada');
        if (precisao && precisao !== 'exato') {
            rotulo += ' · localização aproximada';
        }
        marca.bindTooltip(rotulo, {
            permanent: true, direction: 'top', offset: [0, -12],
            className: 'prox-mapa__destaque-label'
        });
        if (cnpjEmpresa) {
            var urlEmpresa = '/empresa/' + encodeURIComponent(cnpjEmpresa) + '/';
            marca.bindPopup(
                '<div class="prox-mapa__popup"><strong>' + esc(nome || 'Empresa') +
                '</strong><p>' + esc(cnpj(cnpjEmpresa)) + '</p>' +
                '<a class="btn btn-sm btn-primary prox-mapa__popup-link" href="' +
                urlEmpresa + '">Abrir ficha</a></div>');
            marca.on('add', function () {
                if (marca.getElement()) marca.getElement().style.cursor = 'pointer';
            });
        }
        marca.addTo(camadaDestaque);
        mapa.setView([lat, lon], Math.max(mapa.getZoom(), 17));
        if (el.scrollIntoView) el.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }

    var sugestoesEl = document.getElementById('prox-mapa-sugestoes');
    var campoBuscaMapa = document.getElementById('prox-mapa-busca-empresa');
    var botaoLimparBusca = document.getElementById('prox-mapa-busca-limpar');
    var ultimaBuscaNome = '';

    function atualizarLimparBusca() {
        if (botaoLimparBusca && campoBuscaMapa) {
            botaoLimparBusca.hidden = !campoBuscaMapa.value;
        }
    }
    if (campoBuscaMapa) {
        campoBuscaMapa.addEventListener('input', atualizarLimparBusca);
    }
    if (botaoLimparBusca) {
        botaoLimparBusca.addEventListener('click', function () {
            if (campoBuscaMapa) campoBuscaMapa.value = '';
            camadaDestaque.clearLayers();
            ultimaBuscaNome = '';
            esconderSugestoes();
            avisoBusca('Busca limpa.', false);
            atualizarLimparBusca();
            if (campoBuscaMapa) campoBuscaMapa.focus();
        });
    }

    function esconderSugestoes() {
        if (sugestoesEl) {
            sugestoesEl.hidden = true;
            sugestoesEl.innerHTML = '';
        }
        if (campoBuscaMapa) campoBuscaMapa.setAttribute('aria-expanded', 'false');
    }

    function empresasSugeridas(termo, limite) {
        var vistos = {};
        var itens = [];
        var candidatos = pontosParaBusca();
        for (var i = 0; i < candidatos.length; i++) {
            var p = candidatos[i];
            var nome = p.razao || p.nome || cnpj(p.cnpj);
            var texto = normalizarBusca(nome + ' ' + (p.nome || '') + ' ' + (p.cnpj || ''));
            if (texto.indexOf(termo) === -1) continue;
            var chave = normalizarBusca(nome + '|' + (p.cnpj || ''));
            if (vistos[chave]) continue;
            vistos[chave] = true;
            itens.push(p);
            if (itens.length >= limite) break;
        }
        return itens;
    }

    var sugestoesTimer = null;
    var sugestoesSeq = 0;

    function renderSugestoes(itens) {
        if (!sugestoesEl) return;
        if (!itens || !itens.length) { esconderSugestoes(); return; }
        sugestoesEl.innerHTML = '';
        var vistos = {};
        itens.forEach(function (p) {
            var chave = String(p.cnpj || '');
            if (vistos[chave]) return;
            vistos[chave] = true;
            var nome = p.razao || p.nome || cnpj(p.cnpj);
            var botao = document.createElement('button');
            botao.type = 'button';
            botao.className = 'prox-mapa__sugestao';
            botao.setAttribute('role', 'option');
            botao.innerHTML = '<span class="prox-mapa__sugestao-nome"></span>'
                + '<span class="prox-mapa__sugestao-cnpj"></span>';
            botao.querySelector('.prox-mapa__sugestao-nome').textContent = nome;
            botao.querySelector('.prox-mapa__sugestao-cnpj').textContent = cnpj(p.cnpj);
            botao.addEventListener('mousedown', function (evento) {
                evento.preventDefault();
            });
            botao.addEventListener('click', function () {
                localizarSugestao(p);
            });
            sugestoesEl.appendChild(botao);
        });
        sugestoesEl.hidden = false;
        if (campoBuscaMapa) campoBuscaMapa.setAttribute('aria-expanded', 'true');
    }

    function buscarEmpresasServidor(termo) {
        var url = '/proximidade/busca-empresa/?q=' + encodeURIComponent(termo)
            + '&lat=' + encodeURIComponent(origem[0])
            + '&lon=' + encodeURIComponent(origem[1]);
        if (dados && dados.raio) url += '&raio=' + encodeURIComponent(dados.raio);
        return fetch(url, { headers: { 'Accept': 'application/json' },
                            credentials: 'same-origin' })
            .then(function (resp) {
                if (!resp.ok) throw new Error('HTTP ' + resp.status);
                return resp.json();
            })
            .then(function (payload) {
                return (payload && payload.resultados) || [];
            })
            .catch(function () { return []; });
    }

    function mostrarSugestoes() {
        if (!sugestoesEl || !campoBuscaMapa) return;
        var termo = normalizarBusca(campoBuscaMapa.value);
        if (termo.length < 2) { esconderSugestoes(); return; }
        var locais = empresasSugeridas(termo, 8);
        if (locais.length) renderSugestoes(locais);
        else esconderSugestoes();
        window.clearTimeout(sugestoesTimer);
        var seq = ++sugestoesSeq;
        var textoAtual = campoBuscaMapa.value;
        sugestoesTimer = window.setTimeout(function () {
            if (seq !== sugestoesSeq) return;
            if (normalizarBusca(campoBuscaMapa.value) !== termo) return;
            buscarEmpresasServidor(textoAtual).then(function (remotos) {
                if (seq !== sugestoesSeq) return;
                if (normalizarBusca(campoBuscaMapa.value) !== termo) return;
                var todos = locais.concat(remotos);
                renderSugestoes(todos.slice(0, 8));
            });
        }, 250);
    }

    function exibirResultadoBusca(resultado) {
        var campo = campoBuscaMapa;
        if (!campo) return;
        if (!resultado) {
            ultimaBuscaNome = '';
            avisoBusca('Nenhuma empresa encontrada para "' + campo.value.trim()
                + '". Tente outro nome/CNPJ ou aumente o raio do mapa.', true);
            campo.focus();
            return;
        }
        var coord = coordenadaDe(resultado);
        var nome = resultado.razao || resultado.nome || cnpj(resultado.cnpj);
        var k = Number(resultado.km);
        if (!isFinite(k)) {
            k = distanciaKm(origem[0], origem[1], Number(coord.lat), Number(coord.lon));
        }
        var precisao = resultado.precisao || 'cep';
        destacarEmpresa(coord.lat, coord.lon, nome, resultado.cnpj, precisao);
        campo.value = nome;
        ultimaBuscaNome = nome;
        campo.focus();
        campo.select();
        var msg = 'Empresa localizada: ' + nome + ' · ' + km(k);
        if (precisao !== 'exato') {
            msg += ' · localização aproximada (' +
                (precisao === 'rua' ? 'referência da rua' : 'centro do CEP') + ')';
        }
        avisoBusca(msg, false);
        atualizarLimparBusca();
    }

    function localizarSugestao(p) {
        if (!p || !campoBuscaMapa) return;
        campoBuscaMapa.value = p.razao || p.nome || cnpj(p.cnpj) || campoBuscaMapa.value;
        esconderSugestoes();
        exibirResultadoBusca(p);
    }

    function buscarEmpresaMapa() {
        var campo = campoBuscaMapa;
        if (!campo) return;
        var termo = normalizarBusca(campo.value);
        // Cada clique em Localizar recomeca: apaga destaque e sugestoes antigas.
        camadaDestaque.clearLayers();
        esconderSugestoes();
        if (!termo) {
            avisoBusca('Digite o nome ou o CNPJ de uma empresa.', false);
            campo.focus();
            return;
        }

        var alvo = null;
        var candidatos = pontosParaBusca();
        for (var i = 0; i < candidatos.length; i++) {
            var p = candidatos[i];
            var texto = normalizarBusca(
                (p.razao || '') + ' ' + (p.nome || '') + ' ' + (p.cnpj || ''));
            if (texto.indexOf(termo) !== -1) { alvo = p; break; }
        }

        if (alvo) { exibirResultadoBusca(alvo); return; }
        avisoBusca('Buscando empresa…', false);
        buscarEmpresasServidor(campo.value).then(function (remotos) {
            exibirResultadoBusca(remotos && remotos.length ? remotos[0] : null);
        });
    }

    function arredondarCelula(valor) {
        // PostgreSQL round() arredonda .5 para longe do zero; Math.round()
        // arredonda -x.5 para cima. Em coordenada negativa isso tirava uma
        // empresa da borda da celula e o painel mostrava 12 de 13.
        return valor < 0 ? -Math.round(-valor) : Math.round(valor);
    }

    function dentroRaioBusca(lat, lon) {
        if (!dados.origem || dados.origem.lat === undefined || !dados.raio) return true;
        return distanciaKm(Number(dados.origem.lat), Number(dados.origem.lon),
                           lat, lon) <= Number(dados.raio);
    }

    function desenharPontos(pontos) {
        camadaPagina.clearLayers();
        gruposPagina = [];
        var pontosVisiveisParaBusca = [];
        var visiveis = 0;
        var grupos = {};
        var filtrado = el.getAttribute('data-filtrado') === '1';
        if (filtrado) {
            // No recorte filtrado o cliente recebe todas as empresas do mapa
            // (ate 2000) e agrupa por uma grade que afina com o zoom. Assim
            // nao desenhamos 1.682 bolinhas de 1 empresa em zoom de cidade.
            var z = mapa.getZoom();
            var grade = z >= 16 ? 0.0002 : z >= 14 ? 0.0005
                : z >= 12 ? 0.001 : z >= 10 ? 0.005 : 0.02;
            pontosFiltradosAtuais = pontos || [];
        }
        (pontos || []).forEach(function (ponto) {
            var coord = coordenadaDe(ponto);
            var lat = coord.lat;
            var lon = coord.lon;
            if (!isFinite(lat) || !isFinite(lon)) return;
            // Vale para os dois modos: nenhum ponto fora do raio pesquisado.
            if (!dentroRaioBusca(lat, lon)) return;
            visiveis += 1;
            var chave = filtrado
                ? (Math.round(lat / grade) + ',' + Math.round(lon / grade))
                : (lat.toFixed(5) + ',' + lon.toFixed(5));
            if (!grupos[chave]) {
                grupos[chave] = { lat: lat, lon: lon, km: Number(ponto.km) || 0, itens: [] };
            }
            var itemVisivel = Object.assign({}, ponto, { precisao: coord.precisao });
            grupos[chave].itens.push(itemVisivel);
            pontosVisiveisParaBusca.push(itemVisivel);
            grupos[chave].km = Math.min(grupos[chave].km, Number(ponto.km) || 0);
        });

        pontosMapaAtuais = pontosVisiveisParaBusca;
        pontosFiltradosAtuais = pontosVisiveisParaBusca;

        Object.keys(grupos).forEach(function (chave) {
            var grupo = grupos[chave];
            var n = grupo.itens.length;
            var indiceGrupoPagina = gruposPagina.length;
            gruposPagina.push(grupo);
            var titulo = (filtrado && n > 1)
                ? fmt(n) + ' empresas nesta área'
                : (grupo.itens[0].endereco || 'CEP sem logradouro');

            // Precisao do ponto: endereco (CNEFE), rua (media da rua no CEP) ou
            // centro do CEP. Muda o texto do balao.
            var precisao = 'cep';
            grupo.itens.forEach(function (ponto) {
                if (ponto.precisao === 'exato') precisao = 'exato';
                else if (ponto.precisao === 'rua' && precisao !== 'exato') precisao = 'rua';
            });
            var rotuloPrecisao = precisao === 'exato' ? 'endereço localizado'
                : (precisao === 'rua' ? 'referência da rua' : 'centro do CEP');

            var itens = grupo.itens.slice(0, 8).map(function (ponto) {
                return '<li><a href="' + esc(ponto.url) + '" target="_blank" rel="noopener">' +
                    esc(ponto.nome || ponto.razao || cnpj(ponto.cnpj)) + '</a>' +
                    '<span class="prox-mapa__popup-meta">' + esc(cnpj(ponto.cnpj)) +
                    ' · ' + km(ponto.km) + '</span></li>';
            }).join('');
            if (n > 8) {
                itens += '<li class="prox-mapa__popup-mais">e mais ' + (n - 8) +
                    ' — clique em Ver todas</li>';
            }

            var acao = n > 1
                ? '<button type="button" class="prox-mapa__popup-link btn btn-sm btn-primary"' +
                  ' data-grupo-pagina="' + indiceGrupoPagina + '">Ver todas as ' +
                  fmt(n) + ' empresas</button>'
                : '<a class="prox-mapa__popup-link" href="#prox-resultados-titulo">' +
                  '<i class="bi bi-list-ul" aria-hidden="true"></i> Ver lista de empresas</a>';
            var conteudo = '<div class="prox-mapa__popup"><strong>' + esc(titulo) + '</strong>' +
                '<p>' + fmt(n) + (n > 1 ? ' empresas' : ' empresa') + ' · ' + km(grupo.km) +
                ' · ' + rotuloPrecisao + '</p><ul>' + itens + '</ul>' + acao + '</div>';

            var tamanho = Math.round(Math.min(38, 24 + Math.log(n + 1) / Math.LN2 * 3));
            var iconeResultado;
            if (n === 1) {
                // Uma empresa: ponto escuro e menor, em vez de bolha laranja
                // com numero 1 (que some no mapa de ruas claro).
                var lado = TOQUE ? 24 : 16;
                iconeResultado = L.divIcon({
                    className: 'prox-mapa__resultado prox-mapa__resultado--um',
                    html: '<span aria-hidden="true"></span>',
                    iconSize: [lado, lado],
                    iconAnchor: [lado / 2, lado / 2]
                });
            } else {
                iconeResultado = L.divIcon({
                    className: 'prox-mapa__resultado',
                    html: '<span>' + fmt(n) + '</span>',
                    iconSize: [tamanho, tamanho],
                    iconAnchor: [tamanho / 2, tamanho]
                });
            }
            var marca = L.marker([grupo.lat, grupo.lon], {
                icon: iconeResultado,
                zIndexOffset: 1000,
                title: fmt(n) + (n > 1 ? ' empresas' : ' empresa') + ' · ' + km(grupo.km)
            }).bindTooltip(
                fmt(n) + (n > 1 ? ' empresas' : ' empresa') + ' · ' + km(grupo.km) +
                ' · ' + rotuloPrecisao,
                { direction: 'top', offset: [0, -tamanho] }
            );
            if (n > 8) {
                // Grupo grande: abre direto o painel com TODAS as empresas,
                // sem a lista curta de 8 + "e mais N".
                marca.on('click', function () { abrirPainelPagina(indiceGrupoPagina); });
            } else {
                marca.bindPopup(conteudo, { maxHeight: 240 });
            }
            camadaPagina.addLayer(marca);
        });
        camadaPagina.addTo(mapa);
        return visiveis;
    }

    desenharPontos(dados.pontos || []);

    // Botao "mostrar todas no mapa": busca o recorte filtrado completo.
    var botaoTodos = document.getElementById('prox-mapa-todos');
    if (botaoTodos) {
        botaoTodos.addEventListener('click', function () {
            if (!window.fetch || todosPedidos) return;
            todosPedidos = true;
            botaoTodos.disabled = true;
            aviso('Carregando todas as empresas do recorte...');
            fetch(botaoTodos.getAttribute('data-url'), {
                headers: { 'Accept': 'application/json' },
                credentials: 'same-origin'
            }).then(function (resposta) {
                return resposta.json();
            }).then(function (payload) {
                if (!payload || payload.erro) {
                    aviso(payload && payload.erro === 'sem-filtro'
                        ? 'Este botão só vale com filtros de atividade/UF/idade/capital.'
                        : 'Não foi possível carregar todos os pontos agora.');
                    botaoTodos.disabled = false;
                    todosPedidos = false;
                    return;
                }
                desenharPontos(payload.pontos || []);
                if (camadaPagina.getLayers().length) {
                    mapa.fitBounds(circulo.getBounds().extend(camadaPagina.getBounds()),
                                   { padding: [16, 16] });
                }
                var texto = fmt(payload.exibidas) + ' empresa(s) no mapa';
                if (payload.total > payload.exibidas) {
                    texto += ' (limite de ' + fmt(payload.exibidas) + ' pontos)';
                }
                aviso(texto);
                botaoTodos.innerHTML = '<i class="bi bi-check2-circle"></i> Todas no mapa';
            }).catch(function () {
                aviso('Não foi possível carregar todos os pontos agora.');
                botaoTodos.disabled = false;
                todosPedidos = false;
            });
        });

        // Para recortes pequenos, carrega todas as bolhas sozinho: o mapa
        // deixa de mostrar só os 20 da página sem exigir um clique.
        var totalFiltrado = Number(el.getAttribute('data-total-filtrado')) || 0;
        if (totalFiltrado > 0 && totalFiltrado <= 2000) {
            window.setTimeout(function () {
                if (botaoTodos && !todosPedidos) botaoTodos.click();
            }, 700);
        }
    }

    // -------------------------------------------------- densidade do raio
    var camadaDensidade = null;
    var densidadePedida = false;
    var todosPedidos = false;

    function desenharDensidade(payload) {
        var celulas = (payload && payload.celulas) || [];
        var graoPayload = Number(payload.grao) || 0.05;
        if (el.getAttribute('data-filtrado') !== '1') {
            // A celula e' uma area: so entra se a area inteira estiver dentro
            // do raio. Assim nada "escapa" pela borda do circulo.
            var raioCelulaGraus = Math.max(0.3, graoPayload * 111.32 / 2);
            celulas = celulas.filter(function (c) {
                return dentroRaioBusca(Number(c[0]), Number(c[1]))
                    && (distanciaKm(Number(dados.origem.lat), Number(dados.origem.lon),
                                    Number(c[0]), Number(c[1])) + raioCelulaGraus)
                       <= (Number(dados.raio) + 0.05);
            });
        }
        if (!celulas.length) {
            aviso('Sem densidade para mostrar neste raio.');
            return;
        }

        var max = 1;
        celulas.forEach(function (celula) {
            if (celula[2] > max) max = celula[2];
        });

        var grupo = L.layerGroup();
        var grao = Number(payload.grao) || 0.005;
        celulas.forEach(function (celula) {
            var n = Number(celula[2]) || 0;
            var forca = Math.sqrt(n / max);
            var marca = L.circleMarker([celula[0], celula[1]], {
                radius: 4 + forca * 20,
                stroke: true,
                color: '#B45309',
                weight: 1,
                opacity: 0.4,
                fillColor: '#F59E0B',
                fillOpacity: 0.16 + forca * 0.5
            });
            marca.bindTooltip(fmt(n) + (n > 1 ? ' empresas' : ' empresa') +
                ' nesta área', { direction: 'top' });
            // Clicar na area abre a consulta de empresas naquele ponto (raio 1 km,
            // mantendo os filtros da tela). A area e uma celula da grade, nao um
            // CEP: o link usa as coordenadas do centro dela.
            var consulta = new URLSearchParams();
            consulta.set('origem', Number(celula[0]).toFixed(6) + ',' +
                         Number(celula[1]).toFixed(6));
            consulta.set('raio', '1');
            if (el.getAttribute('data-matrizes') === '1') consulta.set('matrizes', '1');
            var situacaoAtual = el.getAttribute('data-situacao');
            if (situacaoAtual) consulta.set('situacao', situacaoAtual);
            marca.bindPopup(
                '<div class="prox-mapa__popup"><strong>' + fmt(n) +
                (n > 1 ? ' empresas' : ' empresa') + '</strong>' +
                '<p>área da grade de ~' + fmt(Math.round(grao * 111320)) + ' m · ' +
                km(distanciaKm(origem[0], origem[1], celula[0], celula[1])) + '</p>' +
                '<a class="btn btn-sm btn-primary prox-mapa__popup-link"' +
                ' target="_blank" rel="noopener" href="/proximidade/?' +
                consulta.toString() + '">Abrir consulta aqui' +
                ' <i class="bi bi-box-arrow-up-right" aria-hidden="true"></i></a></div>');
            grupo.addLayer(marca);
        });

        camadaDensidade = grupo;
        // Em zoom afastado a densidade e o nivel de detalhe padrao; no zoom
        // de rua os pontos individuais substituem as areas.
        if ((!toggle || toggle.checked) && mapa.getZoom() < ZOOM_PONTOS) grupo.addTo(mapa);

        var metros = Math.round((Number(payload.grao) || 0.005) * 111320);
        var texto = fmt(celulas.length) + ' área(s) com empresas na grade de ~' +
            fmt(metros) + ' m';
        if (payload.truncado) texto += ' (as mais densas)';
        aviso(texto);
    }

    function carregarDensidade() {
        // Com filtro de atividade/UF/idade/capital a densidade (agregada por
        // CEP) nao conhece esses filtros; o mapa fica so com os pontos da pagina.
        if (el.getAttribute('data-filtrado') === '1') return;
        if (camadaDensidade) {
            if (toggle && toggle.checked) camadaDensidade.addTo(mapa);
            else if (mapa.hasLayer(camadaDensidade)) mapa.removeLayer(camadaDensidade);
            return;
        }
        if (densidadePedida) return;
        densidadePedida = true;

        var url = el.getAttribute('data-densidade-url');
        if (!url || !window.fetch || !window.URLSearchParams) {
            aviso('Densidade do raio indisponível neste navegador.');
            return;
        }

        var params = new URLSearchParams();
        params.set('origem', origem[0].toFixed(6) + ',' + origem[1].toFixed(6));
        params.set('raio', String(raioKm));
        if (el.getAttribute('data-matrizes') === '1') params.set('matrizes', '1');
        var situacao = el.getAttribute('data-situacao');
        if (situacao) params.set('situacao', situacao);

        mostrarCarregando();
        fetch(url + '?' + params.toString(), {
            headers: { 'Accept': 'application/json' },
            credentials: 'same-origin'
        }).then(function (resposta) {
            return resposta.json();
        }).then(function (payload) {
            esconderCarregando();
            if (payload && payload.erro) {
                aviso(payload.erro === 'sem-tabela'
                    ? 'Densidade do raio indisponível nesta base; o mapa mostra só as empresas da página.'
                    : payload.erro);
                return;
            }
            desenharDensidade(payload);
        }).catch(function () {
            esconderCarregando();
            aviso('Não foi possível carregar a densidade do raio.');
        });
    }

    if (toggle) {
        toggle.addEventListener('change', function () {
            if (toggle.checked) {
                carregarTiles();
            } else if (camadaCelulas) {
                if (mapa.hasLayer(camadaCelulas)) mapa.removeLayer(camadaCelulas);
                camadaCelulas.clearLayers();
                ultimaChaveCelulas = '';
                aviso('');
            }
        });
    }

    // Enquadra o circulo do raio: com 1 km o zoom fica no bairro, com 100 km
    // pega a regiao inteira.
    mapa.fitBounds(circulo.getBounds(), { padding: [16, 16] });

    // Botoes "centralizar no mapa" da tabela: movem o mapa para o ponto da
    // empresa sem recarregar a pagina (nao gasta consulta).
    function numeroCoordenada(valor) {
        if (valor === null || valor === undefined) return NaN;
        return Number(String(valor).replace(',', '.'));
    }

    Array.prototype.forEach.call(document.querySelectorAll('.prox-centrar'), function (botao) {
        botao.addEventListener('click', function () {
            // O template pode renderizar coordenada com virgula (pt-BR) e
            // linha.latitude nem sempre existe; o data-lat-endereco prioriza
            // a posicao CNEFE que o mapa esta exibindo.
            var lat = numeroCoordenada(botao.getAttribute('data-lat-endereco'));
            var lon = numeroCoordenada(botao.getAttribute('data-lon-endereco'));
            if (!isFinite(lat) || !isFinite(lon)) {
                lat = numeroCoordenada(botao.getAttribute('data-lat'));
                lon = numeroCoordenada(botao.getAttribute('data-lon'));
            }
            if (!isFinite(lat) || !isFinite(lon)) return;
            destacarEmpresa(lat, lon, botao.getAttribute('data-nome'),
                botao.getAttribute('data-cnpj'));
        });
    });

    // ------------------------------------------------------ zoom de quadra
    // A densidade agrega a grade (uma area com 65 empresas). Os pontos por
    // endereco agora aparecem em QUALQUER zoom (nao so a partir do 14),
    // consultando a AREA VISIVEL (nao o raio inteiro): assim arrastar o mapa
    // carrega as empresas do lugar novo. O limite de 300 pontos evita travar
    // o mapa em recortes grandes; a densidade continua sendo o resumo do raio.
    var ZOOM_PONTOS = 14;
    var camadaPontos = L.layerGroup();
    var camadaGruposCep = L.layerGroup();
    var itensPorGrupo = [];
    var ultimaCargaPontos = null;

    function desenharGruposCep(grupos) {
        camadaGruposCep.clearLayers();
        (grupos || []).forEach(function (g) {
            var n = Number(g.n) || 0;
            if (!n) return;
            // Nunca mostrar grupo fora do raio pesquisado.
            if (dados.origem && dados.raio
                    && !dentroRaioBusca(Number(g.lat), Number(g.lon))) return;
            var zc = mapa.getZoom();
            var fc = zc >= 20 ? 1 : zc >= 19 ? 0.55 : zc >= 18 ? 0.45
                : zc >= 17 ? 0.36 : zc >= 16 ? 0.30
                : zc >= 15 ? 0.25 : zc >= 14 ? 0.20 : 0.16;
            var raio = Math.max(2.5, Math.min(22, 5 + Math.log(n + 1) / Math.LN2 * 2) * fc);
            var marca = L.circleMarker([g.lat, g.lon], {
                radius: raio, color: '#92400E', weight: 1,
                fillColor: '#F59E0B', fillOpacity: 0.24
            });
            marca.bindTooltip(fmt(n) + ' empresas sem endereço exato', {
                direction: 'top'
            });
            var params = new URLSearchParams();
            params.set('origem', Number(g.lat).toFixed(6) + ',' +
                Number(g.lon).toFixed(6));
            params.set('raio', '1');
            if (el.getAttribute('data-matrizes') === '1') params.set('matrizes', '1');
            var sit = el.getAttribute('data-situacao');
            if (sit) params.set('situacao', sit);
            marca.bindPopup(
                '<div class="prox-mapa__popup"><strong>' + fmt(n) +
                ' empresas sem endereço exato</strong>' +
                '<p>agrupadas pelo centro do CEP ' + esc(g.cep || '') + '</p>' +
                '<a class="btn btn-sm btn-primary prox-mapa__popup-link"' +
                ' target="_blank" rel="noopener" href="/proximidade/?' +
                params.toString() + '">Ver empresas nesta área' +
                ' <i class="bi bi-box-arrow-up-right" aria-hidden="true"></i></a></div>');
            camadaGruposCep.addLayer(marca);
        });
        if (camadaGruposCep.getLayers().length) camadaGruposCep.addTo(mapa);
    }
    var pontosPedidos = false;
    var ultimaChavePontos = '';

    function consultaPontos() {
        // Raio que cobre a vista: do centro ate o canto (com 5% de folga).
        var centro = mapa.getCenter();
        var canto = mapa.getBounds().getNorthEast();
        // Buffer de 80%: pequenos arrastos continuam usando os pontos ja
        // carregados, sem piscar/apagar a camada.
        var raioVista = Math.max(0.1,
            distanciaKm(centro.lat, centro.lng, canto.lat, canto.lng) * 1.3);
        var params = new URLSearchParams();
        params.set('origem', centro.lat.toFixed(5) + ',' + centro.lng.toFixed(5));
        params.set('raio', raioVista.toFixed(2));
        if (el.getAttribute('data-matrizes') === '1') params.set('matrizes', '1');
        var sit = el.getAttribute('data-situacao');
        if (sit) params.set('situacao', sit);
        params.set('limite', '500');
        return {
            chave: centro.lat.toFixed(3) + ',' + centro.lng.toFixed(3) + '|' + mapa.getZoom(),
            lat: centro.lat, lon: centro.lng, raio: raioVista,
            url: params.toString()
        };
    }

    function consultaCelulas() {
        var centro = mapa.getCenter();
        var canto = mapa.getBounds().getNorthEast();
        var raioVista = Math.max(0.5,
            distanciaKm(centro.lat, centro.lng, canto.lat, canto.lng) * 1.05);
        // Nao pedir uma area maior que o raio pesquisado (100 km), senao a
        // grade de 100 km vira uma consulta enorme so para preencher a borda.
        raioVista = Math.min(raioVista, Math.min(100, raioKm * 1.1));
        var params = new URLSearchParams();
        params.set('lat', centro.lat.toFixed(5));
        params.set('lon', centro.lng.toFixed(5));
        params.set('raio', raioVista.toFixed(2));
        params.set('zoom', String(mapa.getZoom()));
        if (el.getAttribute('data-matrizes') === '1') params.set('matrizes', '1');
        var sit = el.getAttribute('data-situacao');
        if (sit) params.set('situacao', sit);
        return {
            chave: centro.lat.toFixed(3) + ',' + centro.lng.toFixed(3) +
                '|' + mapa.getZoom(),
            url: params.toString()
        };
    }

    function desenharCelulas(payload) {
        camadaCelulas.clearLayers();
        var celulas = (payload && payload.celulas) || [];
        var graoPayload = Number(payload.grao) || 0.05;
        if (el.getAttribute('data-filtrado') !== '1' && dados.origem
                && dados.origem.lat !== undefined && dados.raio) {
            // So entra a celula cuja area inteira esta dentro do raio; nada
            // escapa pela borda do circulo.
            var raioCelulaGraus = Math.max(0.3, graoPayload * 111.32 / 2);
            celulas = celulas.filter(function (c) {
                return (distanciaKm(Number(dados.origem.lat), Number(dados.origem.lon),
                                    Number(c[0]), Number(c[1])) + raioCelulaGraus)
                       <= (Number(dados.raio) + 0.05);
            });
        }
        if (!celulas.length) {
            aviso('Sem concentração de empresas nesta área.');
            return;
        }
        var max = 1;
        celulas.forEach(function (c) { if (c[2] > max) max = c[2]; });
        var grao = Number(payload.grao) || 0.05;
        var raioCelula = Math.max(0.3, grao * 111.32 / 2);
        celulas.forEach(function (celula) {
            var n = Number(celula[2]) || 0;
            var forca = Math.sqrt(n / max);
            var marca = L.circleMarker([celula[0], celula[1]], {
                radius: 4 + forca * 16,
                color: '#14532D',
                weight: 1,
                opacity: 0.35,
                fillColor: '#16A34A',
                fillOpacity: 0.15 + forca * 0.30
            });
            marca.bindTooltip(fmt(n) + (n > 1 ? ' empresas' : ' empresa') +
                ' nesta área', { direction: 'top' });
            var params = new URLSearchParams();
            params.set('origem', Number(celula[0]).toFixed(6) + ',' +
                Number(celula[1]).toFixed(6));
            params.set('raio', raioCelula.toFixed(2));
            if (el.getAttribute('data-matrizes') === '1') params.set('matrizes', '1');
            var sit = el.getAttribute('data-situacao');
            if (sit) params.set('situacao', sit);
            marca.bindPopup(
                '<div class="prox-mapa__popup"><strong>' + fmt(n) +
                (n > 1 ? ' empresas' : ' empresa') + '</strong>' +
                '<p>concentração nesta área do mapa</p>' +
                '<a class="btn btn-sm btn-primary prox-mapa__popup-link"' +
                ' target="_blank" rel="noopener" href="/proximidade/?' +
                params.toString() + '">Ver empresas nesta área' +
                ' <i class="bi bi-box-arrow-up-right" aria-hidden="true"></i></a></div>');
            camadaCelulas.addLayer(marca);
        });
        camadaCelulas.addTo(mapa);
        if (camadaPontos && mapa.hasLayer(camadaPontos)) mapa.removeLayer(camadaPontos);
        var total = celulas.reduce(function (soma, c) {
            return soma + (Number(c[2]) || 0);
        }, 0);
        var texto = fmt(celulas.length) + ' área(s) · ' + fmt(total) +
            ' empresas na concentração';
        if (payload.limite && celulas.length >= payload.limite) {
            texto += ' (as áreas mais densas)';
        }
        aviso(texto);
    }

    // Cache de tiles so na memoria da sessao. Limite de 80 evita que um
    // cliente que arrasta o mapa por muito tempo acumule centenas de MB.
    var cacheTiles = {};
    var LIMITE_CACHE_TILES = 80;
    function guardarTile(chave, dados) {
        cacheTiles[chave] = dados;
        var chaves = Object.keys(cacheTiles);
        if (chaves.length > LIMITE_CACHE_TILES) {
            delete cacheTiles[chaves[0]];
        }
    }

    function lonParaTile(lon, z) {
        return Math.floor((lon + 180) / 360 * Math.pow(2, z));
    }
    function latParaTile(lat, z) {
        var rad = lat * Math.PI / 180;
        return Math.floor((1 - Math.log(Math.tan(rad) + 1 / Math.cos(rad)) /
            Math.PI) / 2 * Math.pow(2, z));
    }
    function tilesDaVista(z) {
        var b = mapa.getBounds();
        var n = Math.pow(2, z);
        var x1 = Math.max(0, lonParaTile(b.getWest(), z));
        var x2 = Math.min(n - 1, lonParaTile(b.getEast(), z));
        var y1 = Math.max(0, latParaTile(b.getNorth(), z));
        var y2 = Math.min(n - 1, latParaTile(b.getSouth(), z));
        var lista = [];
        for (var x = x1; x <= x2; x++) {
            for (var y = y1; y <= y2; y++) {
                lista.push([z, x, y]);
            }
        }
        return lista;
    }
    function urlTile(tile) {
        var p = new URLSearchParams();
        if (el.getAttribute('data-matrizes') === '1') p.set('matrizes', '1');
        var sit = el.getAttribute('data-situacao');
        if (sit) p.set('situacao', sit);
        return '/proximidade/mapa/tiles/' + tile[0] + '/' + tile[1] + '/' +
            tile[2] + '/?' + p.toString();
    }
    function parametrosFiltrados() {
        var p = new URLSearchParams(window.location.search);
        ['origem', 'raio', 'page', 'pbase', 'limite', 'last_cnpj',
         'last_razao', 'dir', 'ordem', 'pergunta', 'resposta'].forEach(
            function (k) { p.delete(k); });
        // Recorte original: o mapa nunca deve mostrar empresa fora do raio
        // pesquisado, mesmo depois de arrastar/afastar.
        if (dados.origem && dados.raio) {
            if (dados.origem.lat !== undefined && dados.origem.lon !== undefined) {
                p.set('origem_lat', Number(dados.origem.lat).toFixed(6));
                p.set('origem_lon', Number(dados.origem.lon).toFixed(6));
            }
            p.set('raio_busca', String(dados.raio));
        }
        return p;
    }

    function consultaCelulasFiltradas() {
        var centro = mapa.getCenter();
        var canto = mapa.getBounds().getNorthEast();
        var raioVista = Math.max(0.5,
            distanciaKm(centro.lat, centro.lng, canto.lat, canto.lng) * 1.05);
        var p = parametrosFiltrados();
        p.set('lat', centro.lat.toFixed(5));
        p.set('lon', centro.lng.toFixed(5));
        p.set('raio', raioVista.toFixed(2));
        p.set('zoom', String(mapa.getZoom()));
        return {
            chave: centro.lat.toFixed(3) + ',' + centro.lng.toFixed(3) +
                '|' + mapa.getZoom() + '|' + p.toString(),
            url: p.toString()
        };
    }

    function carregarCelulasFiltradas() {
        if (mapa.getZoom() >= ZOOM_PONTOS) return;
        if (!window.fetch) return;
        var consulta = consultaCelulasFiltradas();
        if (consulta.chave === ultimaChaveCelulas
                && camadaCelulas.getLayers().length) return;
        ultimaChaveCelulas = consulta.chave;
        var tokenAtual = ++tokenCelulas;
        mostrarCarregando();
        fetch('/proximidade/mapa/celulas-filtrado/?' + consulta.url, {
            headers: { 'Accept': 'application/json' },
            credentials: 'same-origin'
        }).then(function (r) { return r.json(); }).then(function (payload) {
            esconderCarregando();
            if (tokenAtual !== tokenCelulas) {
                // Uma unica nova tentativa, e so se a vista realmente mudou.
                // Reagendar sempre criava loop de requisicoes iguais.
                var atual = consultaCelulasFiltradas();
                if (atual.chave !== consulta.chave && !retryFiltradoTimer
                        && mapa.getZoom() < ZOOM_PONTOS) {
                    retryFiltradoTimer = window.setTimeout(function () {
                        retryFiltradoTimer = null;
                        carregarCelulasFiltradas();
                    }, 400);
                }
                return;
            }
            if (mapa.getZoom() >= ZOOM_PONTOS) return;
            if (payload && payload.erro) {
                aviso(payload.erro === 'filtro-complexo'
                    ? 'Este filtro usa idade/capital; use “Mostrar todas” para o mapa detalhado.'
                    : 'Não foi possível carregar a concentração filtrada agora.');
                return;
            }
            if (mapa.hasLayer(camadaPagina)) mapa.removeLayer(camadaPagina);
            desenharCelulas(payload);
        }).catch(function () {
            esconderCarregando();
            if (tokenAtual !== tokenCelulas) return;
            aviso('Não foi possível carregar a concentração filtrada agora.');
        });
    }

    function gradeGrupoFiltrado(zoom) {
        return zoom >= 16 ? 0.0002
            : zoom >= 15 ? 0.0005
            : 0.001;
    }

    function desenharGruposFiltrados(grupos, grid) {
        camadaPagina.clearLayers();
        gruposPagina = [];
        var total = 0;
        (grupos || []).forEach(function (g) {
            var n = Number(g.n) || 0;
            if (!n) return;
            total += n;
            var grupo = {
                lat: Number(g.lat), lon: Number(g.lon),
                glat: Number(g.glat), glon: Number(g.glon),
                grid: grid, n: n
            };
            var idx = gruposPagina.length;
            gruposPagina.push(grupo);
            var raio = Math.max(3, Math.min(20,
                4 + Math.log(n + 1) / Math.LN2 * 1.8));
            var marca = L.circleMarker([grupo.lat, grupo.lon], {
                radius: raio, color: '#14532D', weight: 1,
                fillColor: '#16A34A', fillOpacity: 0.30
            });
            marca.bindTooltip(fmt(n) + ' empresas', { direction: 'top' });
            marca.on('click', function () {
                carregarDetalhesGrupoFiltrado(grupo);
            });
            camadaPagina.addLayer(marca);
        });
        camadaPagina.addTo(mapa);
        return total;
    }

    function carregarDetalhesGrupoFiltrado(grupo) {
        var b = grupo.grid;
        var p = parametrosFiltrados();
        p.set('bbox', [
            (grupo.glat * b - b).toFixed(5),
            (grupo.glat * b + b).toFixed(5),
            (grupo.glon * b - b).toFixed(5),
            (grupo.glon * b + b).toFixed(5)
        ].join(','));
        p.set('limite', '300');
        fetch('/proximidade/mapa/filtrado/?' + p.toString(), {
            headers: { 'Accept': 'application/json' },
            credentials: 'same-origin'
        }).then(function (r) { return r.json(); }).then(function (payload) {
            var itens = (payload.pontos || []).filter(function (item) {
                return dentroRaioBusca(Number(item.lat), Number(item.lon))
                    && arredondarCelula(Number(item.lat) / b) === grupo.glat
                    && arredondarCelula(Number(item.lon) / b) === grupo.glon;
            });
            if (!itens.length) {
                aviso('Não foi possível abrir as empresas deste grupo.');
                return;
            }
            mostrarPainelItens(itens, 0, '/proximidade/?' +
                parametrosFiltrados().toString(), false);
        }).catch(function () {
            aviso('Não foi possível abrir as empresas deste grupo.');
        });
    }

    function carregarGruposFiltradosViewport() {
        if (mapa.getZoom() < 13) return;
        if (!window.fetch) return;
        var b = mapa.getBounds();
        var dLat = (b.getNorth() - b.getSouth()) * 0.25;
        var dLon = (b.getEast() - b.getWest()) * 0.25;
        var grid = gradeGrupoFiltrado(mapa.getZoom());
        var p = parametrosFiltrados();
        p.set('bbox', [
            (b.getSouth() - dLat).toFixed(5), (b.getNorth() + dLat).toFixed(5),
            (b.getWest() - dLon).toFixed(5), (b.getEast() + dLon).toFixed(5)
        ].join(','));
        p.set('grid', String(grid));
        var chave = p.toString();
        if (chave === ultimaChavePontos && camadaPagina.getLayers().length) return;
        ultimaChavePontos = chave;
        var tokenAtual = ++tokenPontos;
        mostrarCarregando();
        fetch('/proximidade/mapa/grupos-filtrado/?' + chave, {
            headers: { 'Accept': 'application/json' },
            credentials: 'same-origin'
        }).then(function (r) { return r.json(); }).then(function (payload) {
            esconderCarregando();
            if (tokenAtual !== tokenPontos) {
                if (mapa.getZoom() >= 13 && !retryFiltradoTimer) {
                    retryFiltradoTimer = window.setTimeout(function () {
                        retryFiltradoTimer = null;
                        carregarGruposFiltradosViewport();
                    }, 350);
                }
                return;
            }
            if (payload && payload.erro) {
                if (payload.erro === 'filtro-complexo') {
                    carregarPontosFiltradosViewport();
                } else {
                    aviso('Não foi possível carregar os grupos filtrados.');
                }
                return;
            }
            if (mapa.hasLayer(camadaCelulas)) mapa.removeLayer(camadaCelulas);
            camadaCelulas.clearLayers();
            var total = desenharGruposFiltrados(payload.grupos || [], grid);
            aviso(fmt(total) + ' empresas na área visível');
        }).catch(function () {
            esconderCarregando();
            if (tokenAtual !== tokenPontos) return;
            aviso('Não foi possível carregar os grupos filtrados.');
        });
    }

    function carregarPontosFiltradosViewport() {
        if (mapa.getZoom() < ZOOM_PONTOS) return;
        if (!window.fetch) return;
        var b = mapa.getBounds();
        // Margem de 25% na caixa: ao arrastar perto da borda o grupo nao
        // pisca por sair/entrar da consulta a cada movimento.
        var dLat = (b.getNorth() - b.getSouth()) * 0.25;
        var dLon = (b.getEast() - b.getWest()) * 0.25;
        var p = parametrosFiltrados();
        p.set('bbox', [
            (b.getSouth() - dLat).toFixed(5), (b.getNorth() + dLat).toFixed(5),
            (b.getWest() - dLon).toFixed(5), (b.getEast() + dLon).toFixed(5)
        ].join(','));
        p.set('limite', '1500');
        var chave = p.toString();
        if (chave === ultimaChavePontos && camadaPontos.getLayers().length) return;
        ultimaChavePontos = chave;
        var tokenAtual = ++tokenPontos;
        mostrarCarregando();
        fetch('/proximidade/mapa/filtrado/?' + chave, {
            headers: { 'Accept': 'application/json' },
            credentials: 'same-origin'
        }).then(function (r) { return r.json(); }).then(function (payload) {
            esconderCarregando();
            if (tokenAtual !== tokenPontos) {
                // Resposta de vista anterior: so tenta de novo se a vista
                // realmente mudou; nunca em loop na mesma chave.
                if (mapa.getZoom() >= ZOOM_PONTOS && !retryFiltradoTimer) {
                    var bAtual = mapa.getBounds();
                    var pAtual = parametrosFiltrados();
                    var dLatAtual = (bAtual.getNorth() - bAtual.getSouth()) * 0.25;
                    var dLonAtual = (bAtual.getEast() - bAtual.getWest()) * 0.25;
                    pAtual.set('bbox', [
                        (bAtual.getSouth() - dLatAtual).toFixed(5),
                        (bAtual.getNorth() + dLatAtual).toFixed(5),
                        (bAtual.getWest() - dLonAtual).toFixed(5),
                        (bAtual.getEast() + dLonAtual).toFixed(5)
                    ].join(','));
                    pAtual.set('limite', '1500');
                    if (pAtual.toString() !== chave) {
                        retryFiltradoTimer = window.setTimeout(function () {
                            retryFiltradoTimer = null;
                            carregarPontosFiltradosViewport();
                        }, 400);
                    }
                }
                return;
            }
            if (mapa.getZoom() < ZOOM_PONTOS) return;
            if (payload && payload.erro) {
                aviso('Não foi possível carregar os pontos filtrados agora.');
                return;
            }
            if (mapa.hasLayer(camadaCelulas)) mapa.removeLayer(camadaCelulas);
            camadaCelulas.clearLayers();
            var visiveisRaio = desenharPontos(payload.pontos || []);
            aviso(fmt(visiveisRaio) + ' empresas na área visível');
        }).catch(function () {
            esconderCarregando();
            if (tokenAtual !== tokenPontos) return;
            aviso('Não foi possível carregar os pontos filtrados agora.');
        });
    }

    function carregarTiles() {
        if (mapa.getZoom() >= ZOOM_PONTOS) return;
        if (el.getAttribute('data-filtrado') === '1') return;
        if (toggle && !toggle.checked) {
            if (mapa.hasLayer(camadaCelulas)) mapa.removeLayer(camadaCelulas);
            return;
        }
        if (!window.fetch || celulasPedidas) return;
        var z = Math.max(8, Math.min(12, Math.floor(mapa.getZoom())));
        var tiles = tilesDaVista(z);
        while (tiles.length > 20 && z > 6) {
            z -= 1;
            tiles = tilesDaVista(z);
        }
        if (!tiles.length) return;
        var chave = tiles.map(function (t) { return t.join('/'); }).join('|');
        if (chave === ultimaChaveCelulas && camadaCelulas.getLayers().length) return;
        ultimaChaveCelulas = chave;
        celulasPedidas = true;
        var tokenAtual = ++tokenCelulas;
        mostrarCarregando();
        var tarefas = tiles.map(function (tile) {
            var k = tile.join('/');
            if (cacheTiles[k]) return Promise.resolve(cacheTiles[k]);
            return fetch(urlTile(tile), {
                headers: { 'Accept': 'application/json' },
                credentials: 'same-origin'
            }).then(function (r) { return r.json(); }).then(function (d) {
                guardarTile(k, d);
                return d;
            }).catch(function () { return null; });
        });
        Promise.all(tarefas).then(function (respostas) {
            esconderCarregando();
            celulasPedidas = false;
            if (tokenAtual !== tokenCelulas) return;
            if (mapa.getZoom() >= ZOOM_PONTOS) return;
            var vistos = {};
            var celulas = [];
            var grao = 0.05;
            var total = 0;
            respostas.forEach(function (d) {
                if (!d || d.erro) return;
                grao = Number(d.grao) || grao;
                (d.celulas || []).forEach(function (c) {
                    var k = c[0].toFixed(5) + ',' + c[1].toFixed(5);
                    if (vistos[k]) return;
                    vistos[k] = true;
                    celulas.push(c);
                    total += Number(c[2]) || 0;
                });
            });
            if (!celulas.length) {
                aviso('Sem concentração de empresas nesta área.');
                return;
            }
            desenharCelulas({celulas: celulas, grao: grao,
                total_empresas: total, limite: 2000});
        }).catch(function () {
            esconderCarregando();
            celulasPedidas = false;
            if (tokenAtual !== tokenCelulas) return;
            aviso('Não foi possível carregar a concentração do mapa.');
        });
    }

    function carregarCelulas(alta) {
        if (!alta && mapa.getZoom() >= ZOOM_PONTOS) {
            tokenCelulas += 1;
            if (mapa.hasLayer(camadaCelulas)) mapa.removeLayer(camadaCelulas);
            camadaCelulas.clearLayers();
            return;
        }
        if (el.getAttribute('data-filtrado') === '1') return;
        if (toggle && !toggle.checked) {
            if (mapa.hasLayer(camadaCelulas)) mapa.removeLayer(camadaCelulas);
            return;
        }
        if (!window.fetch) return;
        if (!alta && celulasPedidas) return;
        var consulta = consultaCelulas();
        if (consulta.chave === ultimaChaveCelulas
                && camadaCelulas.getLayers().length) return;
        ultimaChaveCelulas = consulta.chave;
        celulasPedidas = true;
        var tokenAtual = ++tokenCelulas;
        mostrarCarregando();
        fetch('/proximidade/mapa/celulas/?' + consulta.url, {
            headers: { 'Accept': 'application/json' },
            credentials: 'same-origin'
        }).then(function (resposta) {
            return resposta.json();
        }).then(function (payload) {
            esconderCarregando();
            celulasPedidas = false;
            if (tokenAtual !== tokenCelulas) return;
            if (mapa.getZoom() >= ZOOM_PONTOS) return;
            if (payload && payload.erro) {
                aviso(payload.erro === 'sem-tabela'
                    ? 'Concentração indisponível nesta base; aproxime para ver endereços.'
                    : 'Não foi possível carregar a concentração agora.');
                return;
            }
            desenharCelulas(payload);
        }).catch(function (erro) {
            esconderCarregando();
            celulasPedidas = false;
            if (tokenAtual !== tokenCelulas) return;
            aviso('Não foi possível carregar a concentração do mapa.');
        });
    }

    function gradeDoZoom(zoom) {
        return zoom >= 20 ? 0.00002
            : zoom >= 19 ? 0.00005
            : zoom >= 18 ? 0.0001
            : zoom >= 17 ? 0.0002
            : zoom >= 16 ? 0.0005
            : 0.001;
    }

    function consultaGrupos() {
        var centro = mapa.getCenter();
        var canto = mapa.getBounds().getNorthEast();
        var raioVista = Math.max(0.1,
            distanciaKm(centro.lat, centro.lng, canto.lat, canto.lng) * 1.3);
        var p = new URLSearchParams();
        p.set('origem', centro.lat.toFixed(5) + ',' + centro.lng.toFixed(5));
        p.set('raio', raioVista.toFixed(2));
        p.set('grid', String(gradeDoZoom(mapa.getZoom())));
        if (el.getAttribute('data-matrizes') === '1') p.set('matrizes', '1');
        var sit = el.getAttribute('data-situacao');
        if (sit) p.set('situacao', sit);
        return { chave: p.toString(), url: p.toString() };
    }

    function htmlItensGrupo(grupo, indice) {
        var n = Number(grupo.n) || 0;
        var itens = (grupo.itens || []).slice(0, 5).map(function (item) {
            return '<li><a href="' + esc(item.url) + '" target="_blank" rel="noopener">' +
                esc(item.nome || item.razao || cnpj(item.cnpj)) + '</a>' +
                '<span class="prox-mapa__popup-meta">' + esc(cnpj(item.cnpj)) +
                (item.endereco ? ' · ' + esc(item.endereco) : '') + '</span></li>';
        }).join('');
        var acao = n > 1
            ? '<button type="button" class="prox-mapa__popup-link btn btn-sm btn-primary"' +
              ' data-grupo="' + indice + '">Ver as ' + fmt(n) + ' empresas</button>'
            : '<a class="prox-mapa__popup-link btn btn-sm btn-primary" target="_blank"' +
              ' rel="noopener" href="' + esc((grupo.itens && grupo.itens[0] && grupo.itens[0].url) || '#') + '">Abrir ficha</a>';
        return '<div class="prox-mapa__popup"><strong>' + fmt(n) +
            (n > 1 ? ' empresas nesta área' : ' empresa') + '</strong>' +
            '<p>' + (grupo.n_exato > 0 ? 'endereço localizado'
                                      : 'referência de rua (aproximada)') + '</p>' +
            acao + (itens ? '<ul class="prox-mapa__popup-lista">' + itens + '</ul>' : '') +
            '</div>';
    }

    function carregarDetalhesGrupo(grupo, indice, marca, abrirPainel) {
        if (grupo.itens) {
            if (abrirPainel) {
                mostrarPainelItens(grupo.itens, 0,
                    '/proximidade/?' + (grupo.consulta || ''), false);
            } else {
                marca.setPopupContent(htmlItensGrupo(grupo, indice));
            }
            return;
        }
        if (grupo.carregando) return;
        grupo.carregando = true;
        var grade = Number(grupo.grid) || gradeDoZoom(mapa.getZoom());
        var p = new URLSearchParams();
        p.set('grid', String(grade));
        p.set('glat', String(grupo.glat));
        p.set('glon', String(grupo.glon));
        if (el.getAttribute('data-matrizes') === '1') p.set('matrizes', '1');
        var sit = el.getAttribute('data-situacao');
        if (sit) p.set('situacao', sit);
        fetch('/proximidade/mapa/grupo/?' + p.toString(), {
            headers: { 'Accept': 'application/json' },
            credentials: 'same-origin'
        }).then(function (r) { return r.json(); }).then(function (payload) {
            grupo.itens = (payload && payload.itens) || [];
            itensPorGrupo[indice] = grupo;
            if (abrirPainel) {
                mostrarPainelItens(grupo.itens, 0,
                    '/proximidade/?' + (grupo.consulta || ''), false);
            } else {
                marca.setPopupContent(htmlItensGrupo(grupo, indice));
            }
        }).catch(function () {
            aviso('Não foi possível carregar as empresas do grupo agora.', true);
        }).finally(function () {
            grupo.carregando = false;
        });
    }

    function desenharGruposServidor(grupos) {
        camadaPontos.clearLayers();
        itensPorGrupo = [];
        var total = 0;
        var grade = gradeDoZoom(mapa.getZoom());
        (grupos || []).forEach(function (g) {
            var n = Number(g.n) || 0;
            if (!n) return;
            // Nunca mostrar grupo fora do raio pesquisado.
            if (dados.origem && dados.raio
                    && !dentroRaioBusca(Number(g.lat), Number(g.lon))) return;
            total += n;
            var temExato = Number(g.n_exato) > 0;
            var soRua = !temExato && Number(g.n_rua) > 0;
            var estilo;
            if (n === 1 && temExato) {
                estilo = { color: '#F8FAF5', weight: 1.5,
                           fillColor: '#052E16', fillOpacity: 0.92 };
            } else if (n === 1 && soRua) {
                estilo = { color: '#052E16', weight: 1.5,
                           fillColor: '#F8FAF5', fillOpacity: 0.72 };
            } else if (temExato) {
                estilo = { color: '#14532D', weight: 1,
                           fillColor: '#16A34A', fillOpacity: 0.30 };
            } else {
                estilo = { color: '#92400E', weight: 1,
                           fillColor: '#F59E0B', fillOpacity: 0.26 };
            }
            // Bolhas de grupo encolhem no zoom afastado para nao poluir;
            // pontos individuais mantem o tamanho.
            var zoomGrupo = mapa.getZoom();
            var fatorGrupo = zoomGrupo >= 20 ? 1
                : zoomGrupo >= 19 ? 0.55
                : zoomGrupo >= 18 ? 0.45
                : zoomGrupo >= 17 ? 0.36
                : zoomGrupo >= 16 ? 0.30
                : zoomGrupo >= 15 ? 0.25
                : zoomGrupo >= 14 ? 0.20
                : 0.16;
            var fatorPonto = zoomGrupo >= 20 ? 1
                : zoomGrupo >= 19 ? 0.58
                : zoomGrupo >= 18 ? 0.48
                : zoomGrupo >= 17 ? 0.40
                : zoomGrupo >= 16 ? 0.33
                : zoomGrupo >= 15 ? 0.27
                : zoomGrupo >= 14 ? 0.22
                : 0.18;
            var raio = n > 1
                ? Math.max(2.2, Math.min(20,
                    5 + Math.log(n + 1) / Math.LN2 * 1.8) * fatorGrupo)
                : Math.max(2.2, (TOQUE ? 7 : 5) * fatorPonto);
            var grupo = {
                lat: Number(g.lat), lon: Number(g.lon),
                glat: Number(g.glat), glon: Number(g.glon),
                grid: grade, n: n, n_exato: Number(g.n_exato),
                n_rua: Number(g.n_rua), itens: null
            };
            var indice = itensPorGrupo.length;
            itensPorGrupo.push(grupo);
            var marca = L.circleMarker([grupo.lat, grupo.lon], estilo);
            marca.options.radius = raio;
            marca.bindTooltip(n === 1
                ? (soRua ? '1 empresa · referência da rua' : '1 empresa')
                : fmt(n) + ' empresas', { direction: 'top' });
            var consulta = new URLSearchParams();
            consulta.set('origem', Number(grupo.lat).toFixed(6) + ',' +
                Number(grupo.lon).toFixed(6));
            consulta.set('raio', '0.5');
            if (el.getAttribute('data-matrizes') === '1') consulta.set('matrizes', '1');
            var sit = el.getAttribute('data-situacao');
            if (sit) consulta.set('situacao', sit);
            grupo.consulta = consulta.toString();
            // Abre o painel lateral, nao um popup preso na borda do mapa.
            marca.on('click', function () {
                carregarDetalhesGrupo(grupo, indice, marca, true);
            });
            camadaPontos.addLayer(marca);
        });
        camadaPontos.addTo(mapa);
        aviso(fmt((grupos || []).length) + ' grupo(s) · ' +
              fmt(total) + ' empresas na área');
    }

    function carregarGruposZoom() {
        if (mapa.getZoom() < ZOOM_PONTOS) return;
        if (!window.fetch) return;
        var consulta = consultaGrupos();
        if (consulta.chave === ultimaChavePontos
                && camadaPontos.getLayers().length) {
            return;
        }
        ultimaChavePontos = consulta.chave;
        var token = ++tokenPontos;
        mostrarCarregando();
        fetch('/proximidade/mapa/grupos/?' + consulta.url, {
            headers: { 'Accept': 'application/json' },
            credentials: 'same-origin'
        }).then(function (r) { return r.json(); }).then(function (payload) {
            esconderCarregando();
            if (token !== tokenPontos) return;
            if (mapa.getZoom() < ZOOM_PONTOS) return;
            if (payload && payload.erro) {
                aviso(payload.erro);
                return;
            }
            desenharGruposServidor(payload.grupos || []);
            desenharGruposCep(payload.grupos_cep || []);
        }).catch(function () {
            esconderCarregando();
            aviso('Não foi possível carregar os grupos do mapa.');
        });
    }

    function carregarTilesAlta() {
        if (!window.fetch) return;
        var z = Math.max(13, Math.min(15, Math.floor(mapa.getZoom())));
        var tiles = tilesDaVista(z);
        if (tiles.length > 24) return;
        var token = ++tokenCelulas;
        mostrarCarregando();
        var tarefas = tiles.map(function (t) {
            var k = t.join('/');
            if (cacheTiles[k]) return Promise.resolve(cacheTiles[k]);
            return fetch(urlTile(t), {
                headers: { 'Accept': 'application/json' },
                credentials: 'same-origin'
            }).then(function (r) { return r.json(); }).then(function (d) {
                guardarTile(k, d);
                return d;
            }).catch(function () { return null; });
        });
        Promise.all(tarefas).then(function (respostas) {
            esconderCarregando();
            if (token !== tokenCelulas) return;
            var vistos = {};
            var celulas = [];
            var grao = 0.05;
            var total = 0;
            respostas.forEach(function (d) {
                if (!d || d.erro) return;
                grao = Number(d.grao) || grao;
                (d.celulas || []).forEach(function (c) {
                    var k = Number(c[0]).toFixed(5) + ',' + Number(c[1]).toFixed(5);
                    if (vistos[k]) return;
                    vistos[k] = true;
                    celulas.push(c);
                    total += Number(c[2]) || 0;
                });
            });
            if (!celulas.length) {
                aviso('Sem concentração de empresas nesta área.');
                return;
            }
            desenharCelulas({celulas: celulas, grao: grao,
                             total_empresas: total, limite: 2000});
        }).catch(function () {
            esconderCarregando();
            aviso('Não foi possível carregar os tiles do mapa.');
        });
    }

    function carregarCelulasAlta() {
        if (!window.fetch) return;
        var centro = mapa.getCenter();
        var canto = mapa.getBounds().getNorthEast();
        var raioVista = Math.max(0.5,
            distanciaKm(centro.lat, centro.lng, canto.lat, canto.lng) * 1.05);
        var p = new URLSearchParams();
        p.set('lat', centro.lat.toFixed(5));
        p.set('lon', centro.lng.toFixed(5));
        p.set('raio', raioVista.toFixed(2));
        p.set('zoom', String(mapa.getZoom()));
        if (el.getAttribute('data-matrizes') === '1') p.set('matrizes', '1');
        var sit = el.getAttribute('data-situacao');
        if (sit) p.set('situacao', sit);
        var token = ++tokenCelulas;
        mostrarCarregando();
        fetch('/proximidade/mapa/celulas/?' + p.toString(), {
            headers: { 'Accept': 'application/json' },
            credentials: 'same-origin'
        }).then(function (r) { return r.json(); }).then(function (payload) {
            esconderCarregando();
            if (token !== tokenCelulas) return;
            if (mapa.getZoom() > 15) return;
            if (payload && payload.erro) {
                aviso('Não foi possível carregar a grade agregada.');
                return;
            }
            desenharCelulas(payload);
        }).catch(function () {
            esconderCarregando();
            aviso('Não foi possível carregar a grade agregada.');
        });
    }

    function carregarPontosZoom() {
        if (el.getAttribute('data-filtrado') !== '1'
                && mapa.hasLayer(camadaPagina)) {
            // A bolha das 20 empresas da pagina nao deve ficar congelada
            // sobre a densidade/pontos quando o usuario muda o zoom.
            mapa.removeLayer(camadaPagina);
        }
        if (mapa.getZoom() >= ZOOM_PONTOS && camadaDensidade
                && mapa.hasLayer(camadaDensidade)) {
            mapa.removeLayer(camadaDensidade);
        }
        if (mapa.getZoom() < ZOOM_PONTOS) {
            tokenPontos += 1;
            if (mapa.hasLayer(camadaPontos)) mapa.removeLayer(camadaPontos);
            camadaPontos.clearLayers();
            pontosZoomAtuais = [];
            pontosPedidos = false;
            ultimaChavePontos = '';
            ultimaCargaPontos = null;
            camadaGruposCep.clearLayers();
            if (mapa.hasLayer(camadaGruposCep)) mapa.removeLayer(camadaGruposCep);
            if (el.getAttribute('data-filtrado') === '1') {
                carregarCelulasFiltradas();
            } else {
                carregarTiles();
            }
            return;
        }
        tokenCelulas += 1;
        if (mapa.hasLayer(camadaCelulas)) mapa.removeLayer(camadaCelulas);
        camadaCelulas.clearLayers();
        if (!window.fetch) return;
        if (el.getAttribute('data-filtrado') === '1') {
            if (mapa.getZoom() >= 14) {
                carregarGruposFiltradosViewport();
            } else {
                carregarCelulasFiltradas();
            }
            return;
        }
        // Escalas mais afastadas (1 km/500 m/300 m) usam SEMPRE a grade
        // agregada de c_mapa_cnae. Nao tentamos agrupar enderecos no request.
        // Tiles agregados apenas em 1 km / 500 m. Em 300 m (z15) e mais
        // perto mostramos os grupos de endereco, que sao clicaveis.
        if (mapa.getZoom() <= 14) {
            carregarTilesAlta();
            return;
        }
        carregarGruposZoom();
        return;
        var consulta = consultaPontos();
        if (ultimaCargaPontos
                && ultimaCargaPontos.zoom === mapa.getZoom()
                && camadaPontos.getLayers().length) {
            var dist = distanciaKm(consulta.lat, consulta.lon,
                                   ultimaCargaPontos.lat, ultimaCargaPontos.lon);
            if (dist < ultimaCargaPontos.raio * 0.45) {
                return;
            }
        }
        if (consulta.chave === ultimaChavePontos && camadaPontos.getLayers().length) {
            return;
        }
        ultimaChavePontos = consulta.chave;
        pontosPedidos = true;
        var tokenAtualPontos = ++tokenPontos;
        mostrarCarregando();
        fetch('/proximidade/mapa/pontos/?' + consulta.url, {
            headers: { 'Accept': 'application/json' },
            credentials: 'same-origin'
        }).then(function (resposta) {
            return resposta.json();
        }).then(function (payload) {
            esconderCarregando();
            pontosPedidos = false;
            // Resposta que chega depois de o usuario afastar o mapa: nao
            // desenhar pontos por cima das areas de concentracao.
            if (tokenAtualPontos !== tokenPontos) return;
            if (mapa.getZoom() < ZOOM_PONTOS) {
                return;
            }
            if (payload && payload.erro) {
                aviso(payload.erro);
                pontosPedidos = false;
                return;
            }
            camadaPontos.clearLayers();
            // O sampler de enderecos e por area visivel; corta o que estiver
            // fora do raio pesquisado (ex.: 100 km em Picarras).
            var pontosVisiveis = (payload.pontos || []).filter(function (ponto) {
                return dentroRaioBusca(Number(ponto.lat), Number(ponto.lon));
            });
            pontosZoomAtuais = pontosVisiveis;
            ultimaCargaPontos = {
                lat: consulta.lat, lon: consulta.lon,
                raio: consulta.raio, zoom: mapa.getZoom()
            };
            desenharGruposCep(payload.grupos_cep || []);
            // Varias empresas podem cair na MESMA coordenada (endereco de rua =
            // media do logradouro, ou centro do CEP). Em vez de empilhar bolinhas,
            // agrupa e escreve quantas sao - so o 'exato' (CNEFE com numero) e
            // realmente um ponto de endereco individual.
            // Agrupamento hierarquico por zoom: no zoom de rua ainda forma
            // bolhas; ao aproximar, a grade diminui e as bolhas viram pontos
            // exatos (solidos) ou referencias de rua (aneis).
            var zoomAtual = mapa.getZoom();
            var grade = zoomAtual >= 20 ? 0.00002
                : zoomAtual >= 19 ? 0.00005
                : zoomAtual >= 18 ? 0.0001
                : zoomAtual >= 17 ? 0.0002
                : zoomAtual >= 16 ? 0.0005
                : 0.001;
            var gruposPontos = {};
            pontosVisiveis.forEach(function (ponto) {
                var chave = Math.round(Number(ponto.lat) / grade) + ',' +
                    Math.round(Number(ponto.lon) / grade);
                if (!gruposPontos[chave]) {
                    gruposPontos[chave] = { lat: ponto.lat, lon: ponto.lon, itens: [] };
                }
                gruposPontos[chave].itens.push(ponto);
            });
            itensPorGrupo = [];
            Object.keys(gruposPontos).forEach(function (chave) {
                var grupo = gruposPontos[chave];
                var n = grupo.itens.length;

                // Consulta que reproduz este ponto na /proximidade/ (para o
                // painel oferecer "abrir na pagina", que conta consulta nova).
                var consulta = new URLSearchParams();
                consulta.set('origem', Number(grupo.lat).toFixed(6) + ',' +
                             Number(grupo.lon).toFixed(6));
                consulta.set('raio', '1');
                if (el.getAttribute('data-matrizes') === '1') consulta.set('matrizes', '1');
                var sitGrupo = el.getAttribute('data-situacao');
                if (sitGrupo) consulta.set('situacao', sitGrupo);
                grupo.consulta = consulta.toString();

                var indiceGrupo = itensPorGrupo.length;
                itensPorGrupo.push(grupo);

                var temExato = grupo.itens.some(function (item) {
                    return item.precisao === 'exato';
                });
                var raio = n > 1 ? Math.min(20, 6 + Math.log(n + 1) / Math.LN2 * 2.2)
                    : (temExato ? 5 : 4);

                // Lista curta (4) para o balao nao cobrir o mapa; a lista completa
                // abre no painel flutuante (sem consulta nova).
                var LIMITE_BALAO = 4;
                var itens = grupo.itens.slice(0, LIMITE_BALAO).map(function (item) {
                    // Sem km por linha: todas estao no mesmo ponto.
                    return '<li><a href="' + esc(item.url) + '" target="_blank" rel="noopener">' +
                        esc(item.nome) + '</a><span class="prox-mapa__popup-meta">' +
                        esc(cnpj(item.cnpj)) + '</span></li>';
                }).join('');
                if (n > LIMITE_BALAO) {
                    itens += '<li class="prox-mapa__popup-mais">e mais ' +
                        (n - LIMITE_BALAO) + '</li>';
                }
                var conteudo = n === 1
                    ? '<p>' + esc(cnpj(grupo.itens[0].cnpj)) + ' · ' + km(grupo.itens[0].km) +
                      ' · ' + textoPrecisao(grupo.itens[0].precisao) + '</p>' +
                      '<a class="prox-mapa__popup-link btn btn-sm btn-primary" href="' +
                      esc(grupo.itens[0].url) + '" target="_blank" rel="noopener">Abrir ficha' +
                      ' <i class="bi bi-box-arrow-up-right" aria-hidden="true"></i></a>'
                    : '<button type="button" class="prox-mapa__popup-link btn btn-sm btn-primary"' +
                      ' data-grupo="' + indiceGrupo + '">Ver as ' + fmt(n) + ' empresas</button>' +
                      '<ul class="prox-mapa__popup-lista">' + itens + '</ul>';

                // Grupo (>1) = verde translucido; uma empresa exacta =
                // ponto escuro solido; uma empresa so com referencia de rua =
                // anel escuro (nao finge precisao de numero).
                var temRua = grupo.itens.some(function (item) {
                    return item.precisao === 'rua';
                });
                var estiloPonto;
                if (!temExato && !temRua) {
                    estiloPonto = { color: '#64748b', weight: 1.2,
                                    fillColor: '#94a3b8', fillOpacity: 0.6 };
                } else if (n === 1 && temExato) {
                    estiloPonto = { color: '#F8FAF5', weight: 2,
                                    fillColor: '#052E16', fillOpacity: 1 };
                } else if (n === 1 && temRua) {
                    estiloPonto = { color: '#052E16', weight: 2,
                                    fillColor: '#F8FAF5', fillOpacity: 0.9 };
                } else if (temExato) {
                    estiloPonto = { color: '#14532D', weight: 1,
                                    fillColor: '#16A34A', fillOpacity: 0.42 };
                } else {
                    estiloPonto = { color: '#92400E', weight: 1,
                                    fillColor: '#F59E0B', fillOpacity: 0.38 };
                }
                // Em celular/tablet o ponto individual precisa de alvo maior
                // para o toque; no desktop mantem o ponto discreto.
                estiloPonto.radius = n === 1 ? (TOQUE ? 9 : 6) : raio;
                var marca = L.circleMarker([grupo.lat, grupo.lon], estiloPonto);
                marca.bindTooltip(n > 1 ? fmt(n) + ' empresas'
                    : esc(grupo.itens[0].nome), { direction: 'top' });
                var tituloBalao = n === 1 ? esc(grupo.itens[0].nome) : '';
                marca.bindPopup('<div class="prox-mapa__popup' +
                    (n > 1 ? ' prox-mapa__popup--grupo' : '') + '">' +
                    (tituloBalao ? '<strong>' + tituloBalao + '</strong>' : '') +
                    conteudo + '</div>', { maxHeight: 240 });
                camadaPontos.addLayer(marca);
            });
            camadaPontos.addTo(mapa);
            var totalPontos = (payload.pontos || []).length;
            var limitePontos = Number(payload.limite) || 500;
            var prefixo = payload.modo === 'cep'
                ? 'Pontos por CEP (endereço indisponível nesta área). '
                : '';
            aviso(prefixo + fmt(totalPontos) + ' empresas na área visível (até '
                + fmt(limitePontos) + ')' +
                (totalPontos >= limitePontos ? ' - aproxime para ver mais' : '') +
                '. Arraste para ver outras.');
        }).catch(function () {
            esconderCarregando();
            pontosPedidos = false;
            if (tokenAtualPontos !== tokenPontos) return;
            aviso('Não foi possível carregar os pontos individuais agora.');
        });
    }

    // Painel flutuante com TODAS as empresas do grupo. Os dados ja vieram na
    // consulta da area visivel: abrir a lista nao conta consulta nova.
    function mostrarPainelItens(itens, kmRef, linkHref, ocultarLink) {
        var painel = document.getElementById('prox-painel');
        if (!painel || !itens || !itens.length) return;
        var n = itens.length;
        var contagem = document.getElementById('prox-painel-contagem');
        var explicacao = document.getElementById('prox-painel-explicacao');
        var filtro = document.getElementById('prox-painel-filtro');
        var lista = document.getElementById('prox-painel-lista');
        var link = document.getElementById('prox-painel-link');
        if (contagem) {
            contagem.textContent = '(' + fmt(n) + ' empresas · '
                + km(kmRef || itens[0].km) + ' da origem)';
        }
        if (explicacao) {
            var temRua = itens.some(function (item) {
                return item.precisao === 'rua';
            });
            var temGenerico = itens.some(function (item) {
                return item.cep_generico;
            });
            var soExato = itens.every(function (item) {
                return item.precisao === 'exato';
            });
            explicacao.hidden = n <= 1;
            if (soExato) {
                explicacao.textContent = 'Estas empresas estão na mesma '
                    + 'coordenada de endereço ou centro do CEP e aparecem '
                    + 'agrupadas no mapa.';
            } else if (temRua) {
                explicacao.textContent = 'A coordenada é a referência da rua. '
                    + 'Endereços com números diferentes no mesmo logradouro '
                    + 'podem cair no mesmo ponto do mapa; a posição é aproximada.';
            } else if (temGenerico) {
                explicacao.textContent = 'Estas empresas compartilham o CEP '
                    + 'genérico do município. Endereços diferentes podem cair no '
                    + 'mesmo ponto; a posição é aproximada.';
            } else {
                explicacao.textContent = 'A coordenada é o centro do CEP. '
                    + 'Endereços diferentes dentro do mesmo CEP podem cair no '
                    + 'mesmo ponto do mapa; a posição é aproximada.';
            }
        }
        var linhas = itens.map(function (item) {
            var endereco = item.endereco
                ? '<span class="prox-painel__endereco">' + esc(item.endereco) + '</span>'
                : '';
            return '<li><a href="' + esc(item.url) + '" target="_blank" rel="noopener">' +
                esc(item.nome) + '</a><span class="prox-mapa__popup-meta">' +
                esc(cnpj(item.cnpj)) + '</span>' + endereco + '</li>';
        }).join('');
        lista.innerHTML = linhas;
        if (filtro) {
            filtro.hidden = n <= 12;
            filtro.value = '';
            filtro.oninput = function () {
                var termo = filtro.value.trim().toLowerCase();
                Array.prototype.forEach.call(lista.children, function (li) {
                    var texto = li.textContent.toLowerCase();
                    li.hidden = termo !== '' && texto.indexOf(termo) === -1;
                });
            };
        }
        if (link) {
            link.hidden = !!ocultarLink;
            if (!ocultarLink) link.href = linkHref || '#prox-resultados-titulo';
        }
        mapa.closePopup();
        painel.hidden = false;
        if (filtro && !filtro.hidden) filtro.focus();
    }

    function abrirPainelGrupo(indice) {
        var grupo = itensPorGrupo[indice];
        if (!grupo) return;
        mostrarPainelItens(grupo.itens, grupo.itens[0].km,
            '/proximidade/?' + (grupo.consulta || ''), false);
    }

    function abrirPainelPagina(indice) {
        var grupo = gruposPagina[indice];
        if (!grupo) return;
        mostrarPainelItens(grupo.itens, grupo.km, '#prox-resultados-titulo', true);
    }

    (function ligarFecharPainel() {
        var painel = document.getElementById('prox-painel');
        var fechar = document.getElementById('prox-painel-fechar');
        if (!painel || !fechar) return;
        fechar.addEventListener('click', function () { painel.hidden = true; });
        document.addEventListener('keydown', function (evento) {
            if (evento.key === 'Escape') painel.hidden = true;
        });
    }());

    el.addEventListener('click', function (evento) {
        var alvo = evento.target;
        var botaoPagina = alvo && alvo.closest
            ? alvo.closest('[data-grupo-pagina]') : null;
        if (botaoPagina) {
            evento.preventDefault();
            abrirPainelPagina(Number(botaoPagina.getAttribute('data-grupo-pagina')));
            return;
        }
        var botao = alvo && alvo.closest ? alvo.closest('[data-grupo]') : null;
        if (!botao) return;
        evento.preventDefault();
        abrirPainelGrupo(Number(botao.getAttribute('data-grupo')));
    });

    var botaoBuscaMapa = document.getElementById('prox-mapa-busca-btn');
    if (botaoBuscaMapa) botaoBuscaMapa.addEventListener('click', buscarEmpresaMapa);
    if (campoBuscaMapa) {
        campoBuscaMapa.setAttribute('aria-expanded', 'false');
        campoBuscaMapa.addEventListener('input', mostrarSugestoes);
        campoBuscaMapa.addEventListener('focus', mostrarSugestoes);
        campoBuscaMapa.addEventListener('click', function () {
            if (ultimaBuscaNome
                    && normalizarBusca(campoBuscaMapa.value)
                        === normalizarBusca(ultimaBuscaNome)) {
                campoBuscaMapa.select();
            }
        });
        campoBuscaMapa.addEventListener('keydown', function (evento) {
            if (evento.key === 'Enter') {
                evento.preventDefault();
                buscarEmpresaMapa();
            } else if (evento.key === 'Escape') {
                esconderSugestoes();
            }
        });
    }
    document.addEventListener('click', function (evento) {
        if (sugestoesEl && !sugestoesEl.contains(evento.target)
                && evento.target !== campoBuscaMapa) {
            esconderSugestoes();
        }
    });

    // ---------------------------------------------------------- regua
    // Mede a distancia em linha reta entre dois cliques no mapa. Nao faz
    // consulta: usa apenas as coordenadas do Leaflet (mesma formula haversine).
    var medindo = false;
    var pontosMedicao = [];
    var camadaMedicao = L.layerGroup().addTo(mapa);
    var btnMedir = document.getElementById('prox-mapa-medir');
    var btnLimpar = document.getElementById('prox-mapa-medir-limpar');
    var statusMedicao = document.getElementById('prox-mapa-medicao');

    function limparMedicao(desligar) {
        pontosMedicao = [];
        camadaMedicao.clearLayers();
        if (statusMedicao) {
            statusMedicao.hidden = true;
            statusMedicao.textContent = '';
        }
        if (btnLimpar) btnLimpar.hidden = true;
        if (desligar) {
            medindo = false;
            el.classList.remove('prox-mapa--medindo');
            if (btnMedir) {
                btnMedir.classList.remove('btn-primary');
                btnMedir.classList.add('btn-outline-secondary');
                btnMedir.innerHTML = '<i class="bi bi-rulers" aria-hidden="true"></i> '
                    + 'Medir distância';
            }
        }
    }

    function mostrarMedicao() {
        if (!statusMedicao || pontosMedicao.length < 2) return;
        var total = 0;
        for (var i = 1; i < pontosMedicao.length; i++) {
            total += pontosMedicao[i - 1].distanceTo(pontosMedicao[i]);
        }
        statusMedicao.hidden = false;
        statusMedicao.textContent = 'Distância em linha reta: ' + km(total / 1000)
            + ' (clique em outro ponto para recomeçar; Limpar apaga).';
    }

    if (btnMedir) {
        btnMedir.addEventListener('click', function () {
            if (medindo) {
                limparMedicao(true);
                return;
            }
            limparMedicao(false);
            medindo = true;
            el.classList.add('prox-mapa--medindo');
            btnMedir.classList.remove('btn-outline-secondary');
            btnMedir.classList.add('btn-primary');
            btnMedir.innerHTML = '<i class="bi bi-x-lg" aria-hidden="true"></i> Cancelar medição';
            if (btnLimpar) btnLimpar.hidden = false;
            if (statusMedicao) {
                statusMedicao.hidden = false;
                statusMedicao.textContent = 'Clique no primeiro ponto do mapa.';
            }
        });
    }
    if (btnLimpar) {
        btnLimpar.addEventListener('click', function () { limparMedicao(true); });
    }

    function adicionarPontoMedicao(ponto) {
        if (!medindo) return;
        if (!ponto || !isFinite(ponto.lat) || !isFinite(ponto.lng)) return;
        if (pontosMedicao.length >= 2) {
            pontosMedicao = [];
            camadaMedicao.clearLayers();
        }
        pontosMedicao.push(ponto);
        L.circleMarker(ponto, {
            radius: 4, color: '#0F766E', weight: 2,
            fillColor: '#ffffff', fillOpacity: 1
        }).addTo(camadaMedicao);
        if (pontosMedicao.length === 1) {
            if (statusMedicao) {
                statusMedicao.hidden = false;
                statusMedicao.textContent = 'Primeiro ponto marcado. Clique no segundo ponto.';
            }
            return;
        }
        L.polyline(pontosMedicao, {
            color: '#0F766E', weight: 3, opacity: 0.9, dashArray: '6 5'
        }).addTo(camadaMedicao);
        var a = pontosMedicao[0];
        var b = pontosMedicao[1];
        var meio = L.latLng((a.lat + b.lat) / 2, (a.lng + b.lng) / 2);
        L.marker(meio, {
            interactive: false,
            icon: L.divIcon({
                className: 'prox-mapa__medicao-label',
                html: esc(km(a.distanceTo(b) / 1000)),
                iconSize: null,
                iconAnchor: [0, 0]
            })
        }).addTo(camadaMedicao);
        mostrarMedicao();
    }

    mapa.on('click', function (evento) {
        if (medindo) adicionarPontoMedicao(evento.latlng);
    });

    // Enquanto mede, o clique em QUALQUER marcador/area tambem vira ponto
    // da regua; captura antes dos handlers dos marcadores para nao abrir a
    // lista de empresas no meio da medicao.
    el.addEventListener('click', function (evento) {
        if (!medindo || !evento.target || !evento.target.closest) return;
        if (!evento.target.closest('.leaflet-marker-icon, .leaflet-interactive')) return;
        evento.preventDefault();
        evento.stopPropagation();
        var ponto = mapa.mouseEventToLatLng(evento);
        adicionarPontoMedicao(ponto);
    }, true);

    var timerPontos = null;
    mapa.on('moveend', function () {
        window.clearTimeout(timerPontos);
        timerPontos = window.setTimeout(function () {
            carregarPontosZoom();
            if (mapa.getZoom() < ZOOM_PONTOS) carregarCelulas();
        }, 300);
    });
    window.setTimeout(carregarTiles, 500);
    window.setTimeout(carregarTiles, 1500);
    carregarPontosZoom();

    // O card nasce com altura 0 se o CSS ainda nao aplicou (fonte/layout) e o
    // container muda de tamanho depois do primeiro paint. Sem redesenhar, o
    // circulo do raio fica achatado (visto em 25/11/2026: 292x225 px).
    var reajustando = false;
    var jaEnquadrou = false;
    function reajustarMapa() {
        if (reajustando) return;
        reajustando = true;
        window.requestAnimationFrame(function () {
            mapa.invalidateSize();
            mapa.eachLayer(function (camada) {
                if (camada.redraw) camada.redraw();
            });
            // O primeiro fitBounds pode ter rodado com o card ainda baixo e
            // escolhido um zoom afastado (o raio de 5 km parecia pequeno).
            // Reenquadra UMA vez quando o card tem altura de verdade.
            if (!jaEnquadrou && mapa.getSize().y > 200) {
                jaEnquadrou = true;
                var limites = circulo.getBounds();
                if (camadaPagina && camadaPagina.getLayers().length) {
                    limites = limites.extend(camadaPagina.getBounds());
                }
                mapa.fitBounds(limites, { padding: [16, 16] });
            }
            reajustando = false;
        });
    }
    if (window.ResizeObserver) {
        new window.ResizeObserver(reajustarMapa).observe(el);
    } else {
        window.addEventListener('resize', reajustarMapa);
    }

    // Gancho de diagnostico (usado em teste manual; nao aparece na tela).
    window.__proxMapa = {
        mapa: mapa,
        pontos: camadaPontos,
        zoom: function () { return mapa.getZoom(); },
        tamanho: function () { return mapa.getSize(); },
        raioKm: function () { return raioKm; },
        raioMetros: function () { return circulo.getRadius(); },
        limites: function () { return circulo.getBounds().toBBoxString(); }
    };

    // Enquadramento inicial: espera o layout assentar para nao fitar num card
    // de altura zero (o que deixava o raio espremido).
    window.setTimeout(reajustarMapa, 300);
}());
