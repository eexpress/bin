#!/usr/bin/perl
# 列出 dnf 安装过的软件
#   1) 安装的软件：仍在系统里的（源仓库 / rpm 文件·URL 分开）
#   2) 安装后又删除的软件：装过、后来又被 remove 的
#   3) 删除的软件：remove 事务里剩下的（不含 2 里已列过的）
# Command line 全空的事务：取 history info 里 Reason=User 的行；有命令文本但解析不出 install 的跳过
use strict;
use warnings;

local $ENV{DNF5_FORCE_COLUMNS} = 400;

sub info_user_pkgs {
    my ($id) = @_;
    local $ENV{LC_ALL} = 'C';
    my @n;
    open my $fh, '-|', 'dnf', 'history', 'info', $id or return;
    while (<$fh>) { push @n, $1 if /^\s*Install\s+(\S+)\s+User\s+/; }
    close $fh;
    return @n;
}

sub pkgname {
    my $n = shift;
    $n =~ s/\.(?:noarch|x86_64|aarch64|i[3-6]86|src)$//;
    my @f = split /-/, $n;
    return @f > 2 ? join('-', @f[ 0 .. $#f - 2 ]) : $n;
}

my (@inst, @rem);
open my $fh, '-|', 'dnf', 'history', 'list', '--reverse' or die "dnf: $!\n";
while (my $line = <$fh>) {
    next unless $line =~ /^\s*(\d+)\s+(.*?)\s+\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\s+(.*)$/;
    my ($id, $cmd, $act) = ($1, $2, $3);
    if ($cmd =~ /(?:^|\s)(install|remove)\s+(.*)$/) {
        my @p = grep { !/^-/ } split /\s+/, $2;
        for (@p) { s/\\x([0-9a-fA-F]{2})/chr hex $1/ge }
        push @{ $1 eq 'install' ? \@inst : \@rem }, @p;
    } elsif ($act =~ /I/ && $cmd !~ /\S/) {      # 命令列全空才回落
        push @inst, map { pkgname($_) } info_user_pkgs($id);
    }
}
close $fh;

my %removed = map { $_ => 1 } @rem;
my %seen;
my @keep = grep { !$removed{$_} && !$seen{$_}++ } @inst;
my %seen2;
my @gone = grep { !$seen2{$_}++ } grep { $removed{$_} } @inst;
my %in_gone = map { $_ => 1 } @gone;
my %seen3;
my @rem_only = grep { !$in_gone{$_} && !$seen3{$_}++ } @rem;

my $BLUE = -t STDOUT ? "\e[1;34m" : "";
my $OFF  = -t STDOUT ? "\e[0m"   : "";
sub is_rpm { m{^(?:https?://|/|~/|.*\.rpm$)} }
sub show {
    my ($title, @list) = @_;
    my @repo = grep { !is_rpm } @list;
    my @rpm  = grep {  is_rpm } @list;
    print "\n$BLUE", "=" x 8, " $title ", "=" x 8, "$OFF\n";
    print "$BLUE\[源仓库]$OFF\n", (@repo ? map { "$_\n" } @repo : "(无)\n");
    print "$BLUE\[rpm 文件/URL]$OFF\n", (@rpm ? map { "$_\n" } @rpm : "(无)\n");
}

show('安装的软件', @keep);
show('安装后又删除的软件', @gone);
show('删除的软件', @rem_only);
