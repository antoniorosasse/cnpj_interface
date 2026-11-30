/* Autocomplete de razao social para os campos de busca de empresas.
   Usa o endpoint existente /busca-rapida/ (indice trigram de c_empresas),
   com debounce e abort para nao consultar a cada tecla. */
(function () {
    'use strict';

    function setup(input, indice) {
        if (!input || input.type === 'hidden' || input.disabled) return;
        var form = input.form || input.closest('form');
        if (!form) return;

        var caixa = document.createElement('div');
        caixa.className = 'ui-empresa-sugestoes';
        caixa.id = 'ui-empresa-sugestoes-' + indice;
        caixa.setAttribute('role', 'listbox');
        caixa.setAttribute('aria-label', 'Empresas sugeridas');
        caixa.hidden = true;

        var wrap = input.closest('.ui-input-icon') || input.parentElement;
        wrap.classList.add('ui-empresa-busca-wrap');
        wrap.appendChild(caixa);

        input.setAttribute('aria-autocomplete', 'list');
        input.setAttribute('aria-controls', caixa.id);
        input.setAttribute('aria-expanded', 'false');

        var timer = null;
        var controlador = null;
        var ultimoTermo = '';

        function esconder() {
            caixa.hidden = true;
            caixa.innerHTML = '';
            input.setAttribute('aria-expanded', 'false');
        }

        function escolher(item) {
            // A busca global transforma qualquer valor com 8+ digitos em CNPJ.
            // Algumas razoes comecam com o CNPJ basico (ex.: "01.850.724 NOME");
            // ao escolher a sugestao, remove esse prefixo para buscar pelo nome.
            var nome = item.razao_social || '';
            nome = nome.replace(/^\s*\d{2}\.\d{3}\.\d{3}\s+/, '');
            input.value = nome;
            esconder();
            if (form.requestSubmit) form.requestSubmit();
            else form.submit();
        }

        function renderizar(itens) {
            if (!itens || !itens.length) { esconder(); return; }
            caixa.innerHTML = '';
            itens.slice(0, 8).forEach(function (item) {
                var botao = document.createElement('button');
                botao.type = 'button';
                botao.className = 'ui-empresa-sugestao';
                botao.setAttribute('role', 'option');
                var nome = document.createElement('span');
                nome.className = 'ui-empresa-sugestao__nome';
                nome.textContent = item.razao_social || '';
                var cnpj = document.createElement('span');
                cnpj.className = 'ui-empresa-sugestao__cnpj';
                cnpj.textContent = (item.cnpj_completo || '').replace(
                    /^(\d{2})(\d{3})(\d{3})(\d{4})(\d{2})$/,
                    '$1.$2.$3/$4-$5');
                botao.appendChild(nome);
                botao.appendChild(cnpj);
                botao.addEventListener('mousedown', function (evento) {
                    evento.preventDefault();
                });
                botao.addEventListener('click', function () { escolher(item); });
                caixa.appendChild(botao);
            });
            caixa.hidden = false;
            input.setAttribute('aria-expanded', 'true');
        }

        function parametrosBusca(termo) {
            var params = new URLSearchParams();
            params.set('q', termo);
            if (!form) return params;
            // Os mesmos filtros do formulario (UF, cidade, situacao, etc.)
            // acompanham a sugestao. Ponteiros de paginacao nao entram.
            var ignorados = {
                razao_social: true, parcial: true, page: true, dir: true,
                ordem: true, pbase: true, last_cnpj: true, last_razao: true
            };
            new FormData(form).forEach(function (valor, chave) {
                if (ignorados[chave]) return;
                if (String(valor) === '') return;
                params.append(chave, valor);
            });
            return params;
        }

        function buscar(termo) {
            if (controlador) controlador.abort();
            controlador = new AbortController();
            fetch('/busca-rapida/?' + parametrosBusca(termo).toString(), {
                headers: { 'Accept': 'application/json' },
                credentials: 'same-origin',
                signal: controlador.signal
            }).then(function (resp) {
                if (!resp.ok) throw new Error('HTTP ' + resp.status);
                return resp.json();
            }).then(function (dados) {
                if (termo !== ultimoTermo) return;
                renderizar((dados && dados.results) || []);
            }).catch(function (erro) {
                if (erro.name !== 'AbortError') esconder();
            });
        }

        input.addEventListener('input', function () {
            var termo = input.value.trim();
            ultimoTermo = termo;
            window.clearTimeout(timer);
            if (termo.length < 3) { esconder(); return; }
            timer = window.setTimeout(function () { buscar(termo); }, 350);
        });

        input.addEventListener('keydown', function (evento) {
            if (evento.key === 'Escape') esconder();
            if (evento.key === 'Enter' && !caixa.hidden) {
                var primeiro = caixa.querySelector('.ui-empresa-sugestao');
                if (primeiro) {
                    evento.preventDefault();
                    primeiro.click();
                }
            }
        });

        document.addEventListener('click', function (evento) {
            if (!caixa.contains(evento.target) && evento.target !== input) esconder();
        });
    }

    var inputs = document.querySelectorAll('input[name="razao_social"]:not([type="hidden"])');
    Array.prototype.forEach.call(inputs, function (input, i) {
        setup(input, i);
    });
})();
